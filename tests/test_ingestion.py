"""Offline tests for the enterprise library. No customer files or live models."""

import asyncio
import hashlib
import importlib.util
import io
import json
import os
import time
import unittest
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zipfile import ZipFile

from azure.core.exceptions import HttpResponseError
from pypdf import PdfWriter

from fde import ingestion


def installation_settings(tenant, admin, admin_type='User'):
    return dict(FDE_ENABLE_KNOWLEDGE='1', FDE_AUTH_MODE='entra', FDE_ENTRA_TENANT_ID=tenant, FDE_INITIAL_ADMIN_ID=admin,
                FDE_INITIAL_ADMIN_TYPE=admin_type, FDE_TRACE_PUBLIC_TURNS='0',
                OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT='false')


PNG = b'\x89PNG\r\n\x1a\nsynthetic'
MODELS = {'completion': 'prebuilt-analyzer-completion-mini', 'embedding': 'prebuilt-analyzer-embedding'}
DEFAULTS = {MODELS['completion']: 'gpt-5.4-mini', MODELS['embedding']: 'text-embedding-3-large'}


def analyzer_definition(name):
    models = {'completion':MODELS['completion']} if name == ingestion.IMAGE_SEARCH else MODELS
    return dict(analyzerId=name, status='ready', models=models,
                supportedModels={purpose: [DEFAULTS[alias]] for purpose, alias in models.items()})


def pdf(*, protected=False, pages=1):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=400, height=500)
    if protected:
        writer.add_attachment('embedded.pdf', b'synthetic')
    stream = io.BytesIO()
    writer.write(stream)
    return stream.getvalue()


def office(main, *, macro=False):
    stream = io.BytesIO()
    with ZipFile(stream, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr(main, '<document/>')
        if macro:
            archive.writestr('xl/vbaProject.bin', b'synthetic')
    return stream.getvalue()


class CloudStorageContract(unittest.TestCase):
    def test_blob_sdk_reservation_and_conditional_recovery(self):
        try:
            from azure.storage.blob import ContainerClient
        except ModuleNotFoundError as error:
            if error.name not in ('azure.storage', 'azure.storage.blob'):
                raise
            self.skipTest('Requires the hosted Blob SDK')
        from azure.core.credentials import AccessToken
        from azure.core.pipeline.transport import RequestsTransport
        from requests import Response, Session
        from fde.azure_storage import Copies

        state, requests = {}, []
        credential = SimpleNamespace(get_token=Mock(return_value=AccessToken('fixture', int(time.time())+3600)))

        @contextmanager
        def transaction(*, write=False):
            self.assertTrue(write)
            yield state

        def send(request, **options):
            address = urlsplit(request.url)
            self.assertEqual(address.netloc, 'synthetic.blob.core.windows.net')
            self.assertEqual(address.path, '/originals/partition/'+copies.key(transfer, 0))
            self.assertEqual(request.headers.get('Authorization'), 'Bearer fixture')
            requests.append(request.method)
            response = Response()
            response.request = request
            response.url = request.url
            response.status_code = {'PUT':201, 'GET':206, 'HEAD':200, 'DELETE':202}[request.method]
            response.raw = io.BytesIO()
            response.headers.update({'ETag':'"0x123"', 'x-ms-blob-type':'BlockBlob', 'Content-Length':'0',
                                     'Last-Modified':'Mon, 21 Dec 2026 11:00:00 GMT'})
            if request.method == 'PUT':
                self.assertEqual(request.body, PNG)
                self.assertEqual(request.headers['If-None-Match'], '*')
                self.assertEqual(request.headers['x-ms-meta-fde_transfer'], transfer['ticket'])
            elif request.method == 'GET':
                self.assertEqual(request.headers['If-Match'], '"0x123"')
                self.assertEqual(request.headers['x-ms-range'], f'bytes=0-{len(PNG)}')
                response.headers.update({'Content-Length':str(len(PNG)), 'Content-Range':f'bytes 0-{len(PNG)-1}/{len(PNG)}'})
                response.raw = io.BytesIO(PNG)
            elif request.method == 'HEAD':
                response.headers.update({'Content-Length':str(len(PNG)), 'x-ms-meta-fde_transfer':transfer['ticket']})
            else:
                self.assertEqual(request.headers['If-Match'], '"0x123"')
            return response

        with Session() as session, patch.object(session, 'send', side_effect=send):
            transport = RequestsTransport(session=session, session_owner=False, use_env_settings=False)
            with ContainerClient('https://synthetic.blob.core.windows.net', 'originals', credential=credential,
                                 transport=transport, retry_total=0) as container:
                copies = Copies(container, 'partition')
                transfer = copies.reserve(state, uuid4().hex, 1, [len(PNG)])
                ref = copies.store(transfer['source'], 1, PNG, transfer=transfer)
                self.assertEqual(ref['etag'], '"0x123"')
                self.assertEqual(copies.read(ref, len(PNG)), PNG)
                copies.discard(SimpleNamespace(transaction=transaction), transfer)
            self.assertEqual(requests, ['PUT', 'GET', 'HEAD', 'DELETE'])
        self.assertFalse(state['staging'])

    def test_worker_heartbeat_is_separate_and_expires(self):
        import httpx
        from fde.azure_storage import AzureStorage

        entity = {}

        def metadata(request):
            self.assertTrue(request.url.path.endswith("RowKey='worker')"))
            if request.method == 'PUT':
                entity.update(json.loads(request.content))
                return httpx.Response(204)
            return httpx.Response(200 if entity else 404, json=entity)

        identity = Mock()
        identity.get_token.return_value.token = 'test'
        store = AzureStorage('example', 'test:example', identity, transport=httpx.MockTransport(metadata))
        self.addCleanup(store.close)
        self.assertFalse(store.worker_status('first')['online'])
        store.report_worker('first', ingestion=True, receipts=True, documents=False, photos=True)
        self.assertTrue(store.worker_status('first')['online'])
        self.assertFalse(store.worker_status('first')['documents'])
        self.assertFalse(store.worker_status('another')['online'])
        with patch('fde.azure_storage.time', return_value=time.time()+180):
            self.assertFalse(store.worker_status('first')['online'])

    def test_catalog_and_queue(self):
        import httpx
        from fastapi import HTTPException
        from fde.azure_storage import AzureStorage

        entity = {}
        job = uuid4().hex

        def send(request):
            self.assertEqual(request.url.scheme, 'https')
            self.assertEqual(request.headers['Authorization'], 'Bearer synthetic')
            if request.url.host == 'example.table.core.windows.net':
                if request.method == 'GET':
                    if not entity:
                        return httpx.Response(404, headers={'x-ms-error-code': 'ResourceNotFound'})
                    return httpx.Response(200, json=entity, headers={'etag': 'v1'})
                if request.method == 'POST':
                    entity.update(json.loads(request.content))
                    return httpx.Response(204)
                self.assertEqual(request.headers['If-Match'], 'v1')
                return httpx.Response(412)
            self.assertEqual(request.url.host, 'example.queue.core.windows.net')
            if request.method == 'POST':
                self.assertEqual(request.content, f'<QueueMessage><MessageText>{job}</MessageText></QueueMessage>'.encode())
                return httpx.Response(201)
            if request.method == 'GET':
                expected = '30' if '/scan-results/' in request.url.path else '960'
                self.assertEqual(request.url.params['visibilitytimeout'], expected)
                return httpx.Response(200, text=f'<QueueMessagesList><QueueMessage><MessageId>{uuid4()}</MessageId>'
                                      '<PopReceipt>receipt</PopReceipt><DequeueCount>1</DequeueCount>'
                                      f'<MessageText>{job}</MessageText></QueueMessage></QueueMessagesList>')
            self.assertEqual(request.url.params['popreceipt'], 'receipt')
            return httpx.Response(204)

        credential = Mock()
        credential.get_token.return_value.token = 'synthetic'
        store = AzureStorage('example', 'tenant:api', credential, transport=httpx.MockTransport(send))
        self.addCleanup(store.close)
        with store.transaction(write=True) as state:
            state['sources'][job] = 'x' * 60000
        self.assertEqual(entity['Blocks'], 2)
        with store.transaction() as data:
            self.assertEqual(len(data['sources'][job]), 60000)
        with store.transaction(write=True):
            pass
        with self.assertRaises(HTTPException) as conflict, store.transaction(write=True) as state:
            state['sources'].clear()
        self.assertEqual(conflict.exception.status_code, 409)
        with self.assertRaises(ingestion.IngestionError):
            store.send('not a ticket')
        store.send(job)
        ticket = store.receive()
        self.assertEqual(ticket[3], job)
        store.acknowledge(ticket)
        self.assertEqual(store.receive('scan-results')[0], 'scan-results')


class AzureLibraryContract(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_recognizes_relocated_app_service_peer(self):
        import httpx
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
        from fde import dialogue, enterprise
        from fde.azure_runtime import app_service_peer
        from fde.identity import EnterpriseEntra

        route = 'eth0 00000000 0100FEA9 0003 0 0 0 00000000 0 0 0\n'
        with patch('pathlib.Path.read_text', return_value='header\n'+route):
            peer = app_service_peer()
        self.assertEqual(peer, '169.254.0.1')
        for invalid in ('', 'malformed', route + route, route.replace('0100FEA9', '0100000A'), route.replace('0003', '0001')):
            with patch('pathlib.Path.read_text', return_value='header\n'+invalid):
                self.assertIsNone(app_service_peer())
        with patch('pathlib.Path.read_text', side_effect=OSError):
            self.assertIsNone(app_service_peer())

        auth = EnterpriseEntra(self.auth.tenant, self.auth.audience, str(uuid4()), 'api.example',
                               admin=str(uuid4()), admin_type='User')
        library, _ = self.pipeline()
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True, proxy_peer=peer)
        proxy = ProxyHeadersMiddleware(app, trusted_hosts='169.254.0.9')
        forwarded = [('x-forwarded-proto', 'https')]
        for address, port in ((peer, 4321), ('169.254.0.2', 4321), (peer, 0)):
            transport = httpx.ASGITransport(app=proxy, client=(address, port))
            async with httpx.AsyncClient(transport=transport, base_url='http://api.example') as client:
                if address != peer or not port:
                    forged = forwarded + [('x-forwarded-for', peer)]
                    self.assertEqual((await client.get('/', headers=forged)).status_code, 400)
                    continue
                for headers in ([], [('x-forwarded-proto', 'http')], forwarded * 2, forwarded + [('host', 'other.example')]):
                    self.assertEqual((await client.get('/', headers=headers)).status_code, 400)
                for route in ('/', '/healthz', '/auth/config'):
                    self.assertEqual((await client.get(route, headers=forwarded)).status_code, 200)
                for route in ('/api/session', '/api/knowledge', '/api/chat'):
                    self.assertEqual((await client.get(route, headers=forwarded)).status_code, 401)

    async def test_gateway_only_accepts_https_from_explicit_proxy(self):
        import httpx
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
        from fde import dialogue, enterprise
        from fde.azure_runtime import gateway_proxies
        from fde.identity import EnterpriseEntra

        for invalid in ('', '*', '0.0.0.0', '::', '10.0.0.0/8', 'proxy.invalid', '127.0.0.1,*', '10.0.0.2,10.0.0.2'):
            with self.assertRaises(ValueError):
                gateway_proxies(invalid)
        auth = EnterpriseEntra(self.auth.tenant, self.auth.audience, str(uuid4()), 'api.example',
                               admin=str(uuid4()), admin_type='User')
        library, _ = self.pipeline()
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        proxy = ProxyHeadersMiddleware(app, trusted_hosts=gateway_proxies('10.0.0.5, ::1'))
        forwarded = {'X-Forwarded-Proto':'https', 'X-Forwarded-For':'192.0.2.4'}
        for peer in ('10.0.0.5', '::1', '10.0.0.6'):
            transport = httpx.ASGITransport(app=proxy, client=(peer, 4321))
            async with httpx.AsyncClient(transport=transport, base_url='http://api.example') as client:
                self.assertEqual((await client.get('/auth/config')).status_code, 400)
                if peer == '10.0.0.6':
                    self.assertEqual((await client.get('/auth/config', headers=forwarded)).status_code, 400)
                    continue
                config = (await client.get('/auth/config', headers=forwarded)).raise_for_status().json()
                self.assertEqual(config['client'], auth.client)
                self.assertEqual((await client.get('/api/chat', headers=forwarded)).status_code, 401)
                self.assertEqual((await client.get('/healthz', headers=forwarded)).status_code, 200)
                self.assertEqual((await client.get('/', headers={**forwarded, 'Host':'different.example'})).status_code, 400)
                duplicate = [('X-Forwarded-Proto','http'), ('X-Forwarded-Proto','https')]
                self.assertEqual((await client.get('/auth/config', headers=duplicate)).status_code, 400)

    async def test_role_factories_are_isolated(self):
        import importlib
        import sys
        import tempfile
        from pathlib import Path
        from types import ModuleType
        import httpx
        from fde import azure_runtime
        from infra.build import package_role

        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            azure_runtime.create_gateway()
        try:
            import azure.storage.blob
            import azure.ai.contentunderstanding
        except ImportError:
            self.skipTest('Hosted Azure SDKs required')
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

        def packaged(role):
            archive = directory/(role+'.zip')
            package_role(role, archive)
            package_role(role, archive, check=True)
            with ZipFile(archive) as bundle:
                bundle.extractall(directory/role)
            module = ModuleType('test_runtime_'+role)
            module.__path__ = [str(directory/role/'fde')]
            self.enterContext(patch.dict(sys.modules, {module.__name__:module}))
            runtime = importlib.import_module(module.__name__+'.azure_runtime')
            self.enterContext(patch.object(runtime, 'run_background', AsyncMock()))
            if role == 'gateway':
                self.enterContext(patch(module.__name__+'.model.load_dotenv', side_effect=AssertionError('developer settings')))
            else:
                self.assertNotIn(module.__name__+'.model', sys.modules)
            return runtime

        suffix = 'abcdefgh12345'
        workspace = f'fde-workspace-{suffix}-a1b2c3d4e5f6.swedencentral-01.azurewebsites.net'
        env = dict(installation_settings(self.auth.tenant, str(uuid4())), FDE_ENTRA_API_ID=self.auth.audience, FDE_ENTRA_CLIENT_ID=str(uuid4()),
                   FDE_CONFIG_CLIENT_ID=str(uuid4()), FDE_IDENTITY_CLIENT_ID=str(uuid4()), FDE_INSTALLATION_SUFFIX=suffix,
               WEBSITE_HOSTNAME=workspace, FDE_ENTERPRISE_ROLE='gateway',
                   WEBSITE_SITE_NAME='fde-workspace-'+suffix, WEBSITE_RESOURCE_GROUP='example', FDE_RUN_LIVE='1', FDE_MANAGED_IDENTITY='1',
                   FDE_ACCOUNT='ai-fdek-'+suffix, FDE_LIBRARY_ACCOUNT='stfdelib'+suffix, FDE_IQ_SERVICE='srch-fde-'+suffix,
                   FDE_ORIGINALS_CONTAINER='originals', FDE_ANALYSIS_CONTAINER='analysis', FDE_SOURCE_CATALOG='FdeSources',
                   FDE_INGESTION_QUEUE='ingestion', FDE_DEPLOYMENT='gpt-5.4-mini', FDE_ANALYSIS_DEPLOYMENT='gpt-5.4-mini',
                   FDE_EMBEDDING_DEPLOYMENT='text-embedding-3-large', OTEL_SDK_DISABLED='true',
                   FDE_SCAN_TOPIC=f'/subscriptions/{uuid4()}/resourceGroups/example/providers/Microsoft.EventGrid/topics/fde-scans-{suffix}')
        with patch.dict(os.environ, env, clear=True), patch('socket.socket.connect', side_effect=AssertionError('network')):
            gateway = packaged('gateway')
            with patch.dict(os.environ, WEBSITE_DEFAULT_HOSTNAME=workspace, WEBSITE_HOSTNAME='another.example'):
                self.assertEqual(gateway.settings('gateway').host, workspace)
            with patch.dict(os.environ, WEBSITE_DEFAULT_HOSTNAME=f'fde-workspace-{suffix}.azurewebsites.net'):
                self.assertEqual(gateway.settings('gateway').host, os.environ['WEBSITE_DEFAULT_HOSTNAME'])
            for change in [dict(FDE_CONFIG_CLIENT_ID=env['FDE_IDENTITY_CLIENT_ID']), dict(FDE_RUN_LIVE='0'),
                           dict(WEBSITE_DEFAULT_HOSTNAME='other.azurewebsites.net'),
                           dict(FDE_WORKSPACE_HOST='other.azurewebsites.net'), dict(WEBSITE_HOSTNAME=''),
                           dict(WEBSITE_HOSTNAME='other.azurewebsites.net'), dict(WEBSITE_HOSTNAME=workspace+'.invalid'),
                           dict(FORWARDED_ALLOW_IPS='*'), dict(FORWARDED_ALLOW_IPS='0.0.0.0/0'),
                           dict(FDE_IQ_SERVICE='another-service'), dict(FDE_PILOT_GATEWAY='1'), dict(FDE_SCAN_TOPIC=''),
                           dict(FDE_FILE_SCAN_MODE='missing'), dict(FDE_FILE_SCAN_MODE='pilot', FDE_LIBRARY_RESOURCE_ID='other'),
                           dict(WEBSITE_RESOURCE_GROUP='other'), dict(FDE_GROUP_PLATFORM_ID=self.group, FDE_GROUP_OPERATIONS_ID=self.group)]:
                with patch.dict(os.environ, change), self.assertRaises(ValueError):
                    gateway.create_gateway()
            with patch.dict(os.environ, FDE_FILE_SCAN_MODE='pilot', FDE_ENTERPRISE_RESEARCH='1',
                            FDE_INTERACTIVE_DEPLOYMENT='gpt-6.3-astra',
                            FDE_TRACE_ENTERPRISE_TURNS='1', APPLICATIONINSIGHTS_CONNECTION_STRING='InstrumentationKey='+str(uuid4())):
                del os.environ['FDE_SCAN_TOPIC']
                pilot = gateway.create_gateway()
                async with pilot.router.lifespan_context(pilot):
                    self.assertIsNotNone(pilot.state.chat.recorder)
                    self.assertEqual(pilot.state.chat.model.name, 'gpt-6.3-astra')
                    self.assertEqual(os.environ['FDE_DEPLOYMENT'], 'gpt-5.4-mini')
                    self.assertEqual(os.environ['FDE_ANALYSIS_DEPLOYMENT'], 'gpt-5.4-mini')
                    self.assertEqual(pilot.state.chat.image_reader, pilot.state.library.question_images)
                    research = pilot.state.chat.research
                    self.assertIs(research.func, gateway.hosted_research)
                    self.assertIs(research.args[1], pilot.state.chat.model.credential)
                    self.assertEqual(research.args[2], env['FDE_ACCOUNT'])
                    self.assertFalse(pilot.state.library.catalog.scan_required)
                    self.assertNotIn('/api/knowledge/processing/scan-check', {route.path for route in pilot.routes})
                self.assertTrue(research.args[0].is_closed)
            from fde.runtime import ANSWER_MODELS
            for name in ANSWER_MODELS:
                with patch.dict(os.environ, FDE_INTERACTIVE_DEPLOYMENT=name):
                    chosen = gateway.create_gateway()
                    async with chosen.router.lifespan_context(chosen):
                        self.assertEqual(chosen.state.chat.model.name, name)
            with patch.dict(os.environ, FDE_INTERACTIVE_DEPLOYMENT='gpt-6-luna'), self.assertRaises(ValueError):
                gateway.create_gateway()
            app = gateway.create_gateway()
            async with app.router.lifespan_context(app):
                self.assertIsNone(app.state.chat.recorder)
                self.assertEqual(app.state.chat.model.name, 'gpt-5.4-mini')
                self.assertIsNone(app.state.chat.research)
                paths = {route.path for route in app.routes}
                self.assertIn('/api/knowledge/processing/scan-check', paths)
                self.assertIn('/api/chat/turns', paths)
                self.assertFalse(any(path.startswith(('/api/jobs', '/api/preview')) for path in paths))
                self.assertIsNone(app.state.library.index.writer)
                self.assertIsNotNone(app.state.chat.model)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://'+workspace) as client:
                    self.assertIn('data-mode="azure"', (await client.get('/')).raise_for_status().text)
                    self.assertEqual((await client.get('/auth/return')).status_code, 200)
                    self.assertEqual((await client.get('/', headers={'Host':f'fde-workspace-{suffix}.azurewebsites.net'})).status_code, 400)
                    self.assertEqual((await client.get('/api/chat')).status_code, 401)
                    self.assertIn('id="topology"', (await client.get('/icons.svg')).raise_for_status().text)
                    self.assertTrue((await client.get('/msal-browser.js')).raise_for_status().content)
                    self.assertIn(b'lexer', (await client.get('/solo-markdown.js')).raise_for_status().content)
                    self.assertIn(b'export async function render', (await client.get('/fde-topology.js')).raise_for_status().content)
                    self.assertTrue((await client.get('/fde-layout.js')).raise_for_status().content)
                    self.assertIn(b'<svg', (await client.get('/fde-azure2/aks.svg')).raise_for_status().content)
                    self.assertEqual((await client.get('/fde-azure2/not-a-service.svg')).status_code, 401)
            with patch.dict(os.environ, FDE_ENTERPRISE_ROLE='worker', WEBSITE_SITE_NAME='fde-ingest-'+suffix,
                            WEBSITE_HOSTNAME=f'fde-ingest-{suffix}.azurewebsites.net', FDE_WORKSPACE_HOST=workspace):
                consumer = packaged('worker')
                with self.assertRaises(ValueError):
                    consumer.create_worker()
                del os.environ['FDE_CONFIG_CLIENT_ID']
                self.assertEqual(consumer.settings('worker').host, workspace)
                with patch.dict(os.environ, FDE_WORKSPACE_HOST=os.environ['WEBSITE_HOSTNAME']), self.assertRaises(ValueError):
                    consumer.settings('worker')
                worker = consumer.create_worker()
                async with worker.router.lifespan_context(worker):
                    self.assertEqual({route.path for route in worker.routes}, {'/healthz'})
                    self.assertEqual(consumer.run_background.call_count, 4)
                consumer.run_background.reset_mock()
                with patch.dict(os.environ, FDE_FILE_SCAN_MODE='pilot'):
                    del os.environ['FDE_SCAN_TOPIC']
                    worker = consumer.create_worker()
                    async with worker.router.lifespan_context(worker):
                        self.assertEqual([call.args[1] for call in consumer.run_background.call_args_list], [5, 10, 60])

    def setUp(self):
        from fde.azure_catalog import AzureCatalog
        from fde.azure_storage import Copies
        from fde.identity import User, current_user
        from fde.onboarding import ConnectorPolicy

        self.auth = SimpleNamespace(tenant=str(uuid4()), audience=str(uuid4()))
        self.group = str(uuid4())
        self.installation = f'{self.auth.tenant}:{self.auth.audience}'
        self.partition = hashlib.sha256(self.installation.encode()).hexdigest()
        self.account = 'synthetic'
        self.topic = '/subscriptions/synthetic/resourceGroups/group/providers/Microsoft.EventGrid/topics/scans'
        self.state = dict(policy=dict(revision=0, personal_sources=False), sources={}, collections={}, retired=[])
        self.queue = []
        self.copies = {}
        self.copy_metadata = {}
        self.ready = dict(online=True, ingestion=True, receipts=True, documents=True, photos=True)
        self.worker_status = Mock(return_value=self.ready)

        def user(*roles, groups=()):
            return User(f'{self.installation}:{uuid4()}', frozenset(roles), int(time.time()+3600), frozenset(groups))

        self.member = user('FDE.User', groups=[self.group])
        self.other = user('FDE.User')
        self.manager = user('FDE.KnowledgeManager', 'FDE.Admin')
        self.admin = user('FDE.Admin')
        self.as_user = current_user.set
        self.addCleanup(current_user.reset, current_user.set(self.admin))
        self.originals = Copies(self, self.partition)
        self.catalog = AzureCatalog(self, self.originals, self.auth, groups={'platform': self.group}, pipeline='cloud-test',
                        scan_topic=self.topic)
        self.catalog.set_policy(ConnectorPolicy(revision=0, personal_sources=True))
        self.confirm_delivery(self.catalog)
        self.as_user(self.member)

    def confirm_delivery(self, catalog):
        from fde.azure_catalog import ScanCheck
        from fde.azure_library import AzureLibrary

        revision = catalog.scan_check_status(self.state)['revision']
        catalog.start_scan_check(ScanCheck(revision=revision, reviewed=True))
        self.assertTrue(catalog.record_event(json.dumps(self.scan_check_event()), self.topic))
        AzureLibrary(catalog, None, None).purge(self.state['retired'][0])
        self.assertTrue(catalog.delivery_verified(self.state))

    @contextmanager
    def transaction(self, *, write=False):
        state = deepcopy(self.state)
        yield state
        if write:
            self.state = state

    def send(self, job):
        self.queue.append(job)

    def get_blob_client(self, key):
        def upload(data, overwrite, metadata):
            self.assertFalse(overwrite)
            self.assertNotIn(key, self.copies)
            self.copies[key] = data
            self.copy_metadata[key] = dict(metadata)
            return {'etag': '"0x123"'}

        def download(*, offset, length, etag, match_condition):
            from azure.core import MatchConditions

            self.assertEqual(offset, 0)
            self.assertEqual(etag, '"0x123"')
            self.assertEqual(match_condition, MatchConditions.IfNotModified)
            return SimpleNamespace(readall=lambda: self.copies[key][offset:offset+length])

        def properties():
            if key not in self.copies:
                from azure.core.exceptions import ResourceNotFoundError
                error = ResourceNotFoundError('Missing test copy')
                error.error_code = 'BlobNotFound'
                raise error
            return SimpleNamespace(size=len(self.copies[key]), metadata=self.copy_metadata[key], etag='"0x123"')

        def remove(**options):
            self.assertEqual(options['etag'], '"0x123"')
            self.copies.pop(key)
            self.copy_metadata.pop(key)

        return SimpleNamespace(upload_blob=upload, download_blob=download, get_blob_properties=properties, delete_blob=remove)

    def draft(self, data, *, shared=False):
        from fde.onboarding import Authorization, ManifestEntry, SourceCommand, SourceEdit

        key = self.catalog.authorize(Authorization(provider='folder', authorize_sample=False))['id']
        files = [ManifestEntry(path=path, size=len(content), digest=hashlib.sha256(content).hexdigest()) for path, content in data]
        edit = SourceEdit(revision=1, name='Operations', scope='folder-upload', audience='group' if shared else 'personal',
                          group_id='platform' if shared else None, refresh='manual', synthetic=True, files=files)
        self.catalog.save(key, edit)
        result = self.catalog.change(key, 'submit', SourceCommand(revision=2, reviewed=True))
        return key, result['revision']

    def scan(self, key, position=0, **changes):
        ref = self.state['sources'][key]['files'][position]['copy']
        data = dict(blobUri=f'https://synthetic.blob.core.windows.net/originals/{self.partition}/'+ref['key'],
                    eTag='0x123', scanResultType='No threats found', scanResultDetails={'sha256': ref['digest'].upper()})
        event = dict(topic=self.topic, eventType='Microsoft.Security.MalwareScanningResult', dataVersion='1.0',
                     data={**data, **changes})
        return self.catalog.record_event(json.dumps(event), self.topic)

    def test_pilot_intake_needs_worker_and_analyzer_not_scan_delivery(self):
        from fastapi import HTTPException
        from fde.azure_catalog import AzureCatalog, ScanCheck

        def catalog(mode):
            return AzureCatalog(self, self.originals, self.auth, groups=self.catalog.groups, pipeline='cloud-test', scan_mode=mode)

        with self.assertRaises(ValueError):
            catalog('typo')
        pilot = catalog('pilot')
        self.assertNotEqual(pilot.worker_key, catalog('defender').worker_key)
        self.assertFalse(pilot.delivery_verified(self.state))
        self.state.pop('scan_check')
        self.ready['receipts'] = False
        files = [dict(path='Files/test.pdf')]
        pilot.require_intake(self.state, 'folder', files)
        for field in ('online', 'ingestion', 'documents'):
            with patch.dict(self.ready, {field:False}), self.assertRaises(HTTPException):
                pilot.require_intake(self.state, 'folder', files)
        self.as_user(self.admin)
        self.assertEqual(pilot.processing_status()['scan_check']['status'], 'deferred')
        with self.assertRaises(HTTPException):
            pilot.start_scan_check(ScanCheck(revision=0, reviewed=True))
        self.assertNotIn('scan_check', self.state)

    def test_scan_delivery_needs_its_own_receipt(self):
        from fastapi import HTTPException

        self.state.pop('scan_check', None)
        key, revision = self.draft([('Files/test.png', PNG)])
        self.as_user(self.admin)
        status = self.catalog.processing_status()
        self.assertTrue(status['worker']['receipts'])
        self.assertEqual(status['scan_check'], dict(status='not_run', revision=0))
        self.as_user(self.member)
        with self.assertRaises(HTTPException) as blocked:
            self.catalog.upload_size(key, revision, 0)
        self.assertEqual(blocked.exception.status_code, 503)
        with self.assertRaises(HTTPException):
            self.catalog.quarantine(key, revision, 0, PNG)
        self.assertFalse(self.copies or self.queue)

    def scan_check_event(self, **changes):
        ref = self.state['scan_check']['copy']
        key = self.partition+'/'+ref['key']
        event_id = str(uuid4())
        finished = time.strftime('%Y-%m-%dT%H:%M:%S.0000000Z', time.gmtime())
        data = dict(blobUri=f'https://{self.account}.blob.core.windows.net/originals/{key}',
                    correlationId=event_id, scanFinishedTimeUtc=finished,
                    eTag='0x123', scanResultType='No threats found',
                    scanResultDetails=dict(sha256=ref['digest'].upper(), malwareNamesFound=[]))
        return dict(id=event_id, eventTime=finished, metadataVersion='1', topic=self.topic,
                    subject=f'storageAccounts/{self.account}/containers/originals/blobs/{key}',
                    eventType='Microsoft.Security.MalwareScanningResult', dataVersion='1.0',
                    data={**data, **changes})

    def test_scan_delivery_never_clears_another_blob(self):
        from fde.azure_catalog import ScanCheck

        key, revision = self.draft([('Files/test.png', PNG)])
        self.catalog.quarantine(key, revision, 0, PNG)
        self.as_user(self.admin)
        self.catalog.start_scan_check(ScanCheck(revision=1, reviewed=True))
        self.assertEqual(self.catalog.processing_status()['cleanup'], 0)
        self.as_user(self.member)
        self.assertTrue(self.catalog.record_event(json.dumps(self.scan_check_event()), self.topic))
        self.assertEqual(self.state['sources'][key]['status'], 'Quarantined')
        self.assertEqual(self.state['scan_check']['status'], 'delivered')
        self.assertFalse(self.queue)

    async def test_scan_delivery_isolated_from_sources_and_removed_by_gateway(self):
        import base64
        import httpx
        from fastapi import HTTPException
        from fde.azure_catalog import ScanCheck
        from fde.azure_storage import AzureStorage

        library, worker = self.pipeline()
        self.state.pop('scan_check')
        self.as_user(self.admin)
        self.state['policy']['personal_sources'] = False
        self.ready.update(photos=False, documents=False)
        started = self.catalog.start_scan_check(ScanCheck(revision=0, reviewed=True))
        self.assertEqual((started['status'], started['revision'], started['cleanup_pending']), ('waiting', 1, True))
        await library.maintain()
        body, = self.copies.values()
        self.assertRegex(body, rb'^FDE synthetic scan delivery check\n[0-9a-f]{32}\n$')
        self.assertNotIn(body.decode(), str(self.state))
        for revision in (0, 1):
            with self.assertRaises(HTTPException) as busy:
                self.catalog.start_scan_check(ScanCheck(revision=revision, reviewed=True))
            self.assertEqual(busy.exception.status_code, 409)
        self.assertFalse(self.catalog.record_event(json.dumps(self.scan_check_event(eTag='old')), self.topic))
        delayed = self.scan_check_event(scanResultType='Not scanned', scanResultDetails={'notScannedReason':'SAM259215: delayed'})
        self.assertTrue(self.catalog.record_event(json.dumps(delayed), self.topic))
        self.assertEqual(self.catalog.processing_status()['scan_check'], started)
        event = self.scan_check_event()
        encoded = base64.b64encode(json.dumps([event]).encode()).decode()
        message = str(uuid4())
        calls = []

        def queue_transport(request):
            self.assertEqual(request.url.host, 'synthetic.queue.core.windows.net')
            self.assertEqual(request.headers['Authorization'], 'Bearer scan-worker')
            calls.append(request.method)
            if request.method == 'GET':
                self.assertEqual(request.url.path, '/scan-results/messages')
                self.assertEqual(request.url.params['visibilitytimeout'], '30')
                return httpx.Response(200, text=f'<QueueMessagesList><QueueMessage><MessageId>{message}</MessageId>'
                                      '<PopReceipt>receipt+/=</PopReceipt><DequeueCount>1</DequeueCount>'
                                      f'<MessageText>{encoded}</MessageText></QueueMessage></QueueMessagesList>')
            self.assertEqual(request.url.path, '/scan-results/messages/'+message)
            self.assertEqual(request.url.params['popreceipt'], 'receipt+/=')
            self.assertEqual(self.state['scan_check']['status'], 'delivered')
            return httpx.Response(204)

        identity = Mock()
        identity.get_token.return_value.token = 'scan-worker'
        store = AzureStorage(self.account, self.installation, identity, transport=httpx.MockTransport(queue_transport))
        self.addCleanup(store.close)
        self.receive, self.acknowledge = store.receive, store.acknowledge
        self.assertTrue(await worker.consume('scan-results'))
        self.assertEqual(calls, ['GET', 'DELETE'])
        delivered = self.catalog.processing_status()['scan_check']
        self.assertEqual(delivered['status'], 'delivered')
        self.assertTrue(delivered['cleanup_pending'])
        self.assertFalse(self.catalog.delivery_verified(self.state))
        self.assertTrue(await worker.consume('scan-results'))
        self.assertEqual(self.catalog.processing_status()['scan_check'], delivered)
        await library.maintain()
        report = self.catalog.processing_status()
        self.assertEqual(report['scan_check'], dict(delivered, cleanup_pending=False))
        self.assertTrue(self.catalog.delivery_verified(self.state))
        for private in (self.topic, self.admin.owner, self.state['scan_check']['id'], hashlib.sha256(body).hexdigest()):
            self.assertNotIn(private, str(report))
        self.assertFalse(self.copies or self.state['sources'] or self.queue or self.state['retired'] or self.state['staging'])
        self.assertFalse(library.index.mock_calls)

    async def test_scan_delivery_expiry_drift_and_conflicting_verdict(self):
        from fde.azure_catalog import ScanCheck

        library, _ = self.pipeline()
        self.state.pop('scan_check')
        self.as_user(self.admin)
        started = self.catalog.start_scan_check(ScanCheck(revision=0, reviewed=True))
        first = json.dumps(self.scan_check_event())
        with patch.object(self.catalog, 'worker_key', 'another-worker'):
            self.assertFalse(self.catalog.record_event(first, self.topic))
            self.assertEqual(self.catalog.processing_status()['scan_check']['status'], 'configuration_changed')
        with self.assertRaisesRegex(ingestion.IngestionError, 'unexpected_scan_source'):
            other = self.topic+'-other'
            self.catalog.record_event(json.dumps(dict(self.scan_check_event(), topic=other)), other)
        with patch('fde.azure_catalog.time', return_value=started['expires']):
            self.assertTrue(self.catalog.record_event(first, self.topic))
            self.assertEqual(self.catalog.processing_status()['scan_check']['status'], 'expired')
            await library.maintain()
            self.assertFalse(self.copies)
            self.catalog.start_scan_check(ScanCheck(revision=1, reviewed=True))
            self.assertFalse(self.catalog.record_event(first, self.topic))
            current = json.dumps(self.scan_check_event())
            self.assertTrue(self.catalog.record_event(current, self.topic))
            self.assertEqual(self.catalog.processing_status()['scan_check']['status'], 'delivered')
            conflict = self.scan_check_event(scanResultDetails={'sha256':'0'*64})
            self.assertTrue(self.catalog.record_event(json.dumps(conflict), self.topic))
            self.assertTrue(self.catalog.record_event(current, self.topic))
            self.assertEqual(self.catalog.processing_status()['scan_check']['status'], 'rejected')
            await library.maintain()
            self.assertFalse(self.copies or self.queue or self.state['sources'])

    async def test_scan_delivery_uncertain_upload_recovers_without_resending(self):
        from fastapi import HTTPException
        from fde.azure_catalog import ScanCheck

        library, _ = self.pipeline()
        self.state.pop('scan_check')
        self.as_user(self.admin)
        store = self.originals.store

        def interrupted(*args, **options):
            store(*args, **options)
            raise TimeoutError('private transport detail')

        with patch.object(self.originals, 'store', side_effect=interrupted), self.assertRaises(HTTPException) as failed:
            self.catalog.start_scan_check(ScanCheck(revision=0, reviewed=True))
        self.assertEqual(failed.exception.status_code, 503)
        self.assertNotIn('private transport detail', failed.exception.detail)
        pending = self.catalog.processing_status()['scan_check']
        self.assertEqual((pending['status'], pending['cleanup_pending']), ('upload_failed', True))
        with self.assertRaises(HTTPException):
            self.catalog.start_scan_check(ScanCheck(revision=pending['revision'], reviewed=True))
        self.assertEqual(len(self.copies), 1)
        transfer, = self.state['staging'].values()
        self.assertTrue(transfer['closed'])
        with patch('fde.azure_storage.time', return_value=transfer['expires']+1):
            await library.maintain()
        self.assertFalse(self.catalog.processing_status()['scan_check']['cleanup_pending'])
        self.assertFalse(self.copies or self.queue or self.state['staging'])

    async def test_scan_delivery_gates_new_transfers_and_recovers_after_cleanup(self):
        from fastapi import HTTPException
        from fde.azure_catalog import ScanCheck

        library, _ = self.pipeline()
        key, revision = self.draft([('Files/test.png', PNG)])
        self.as_user(self.admin)
        self.catalog.start_scan_check(ScanCheck(revision=1, reviewed=True))
        self.as_user(self.member)
        self.assertFalse(self.catalog.listing()['delivery_verified'])
        with self.assertRaises(HTTPException):
            self.catalog.upload_size(key, revision, 0)
        self.assertTrue(self.catalog.record_event(json.dumps(self.scan_check_event()), self.topic))
        with self.assertRaises(HTTPException):
            self.catalog.quarantine(key, revision, 0, PNG)
        self.assertEqual(len(self.copies), 1)
        await library.maintain()
        self.assertTrue(self.catalog.listing()['delivery_verified'])
        self.assertEqual(self.catalog.upload_size(key, revision, 0), len(PNG))
        proof = self.state['scan_check']
        for change in (dict(worker='other'), dict(finished=proof['expires']), dict(copy={}), dict(digest='different')):
            with patch.dict(proof, change), self.assertRaises(HTTPException):
                self.catalog.upload_size(key, revision, 0)
        self.assertTrue(self.catalog.record_event(json.dumps(self.scan_check_event(scanResultType='Not Scanned')), self.topic))
        self.assertFalse(self.catalog.listing()['delivery_verified'])
        with self.assertRaises(HTTPException):
            self.catalog.quarantine(key, revision, 0, PNG)
        self.assertFalse(self.copies or self.queue)

    def test_scan_delivery_loss_during_copy_discards_only_the_pending_transfer(self):
        from fastapi import HTTPException

        key, revision = self.draft([('Files/test.png', PNG)])
        store = self.originals.store

        def lose_receipt(*args, **kwargs):
            result = store(*args, **kwargs)
            self.catalog.record_event(json.dumps(self.scan_check_event(scanResultType='Error')), self.topic)
            return result

        with patch.object(self.originals, 'store', side_effect=lose_receipt), self.assertRaises(HTTPException) as blocked:
            self.catalog.quarantine(key, revision, 0, PNG)
        self.assertEqual(blocked.exception.status_code, 503)
        self.assertFalse(self.copies or self.state['staging'] or self.queue)
        self.assertEqual(self.state['sources'][key]['files'][0]['state'], 'Pending')

    def test_delayed_scan_stays_quarantined_until_a_matching_verdict(self):
        key, revision = self.draft([('Files/test.png', PNG)])
        uploaded = self.catalog.quarantine(key, revision, 0, PNG)
        delay = dict(notScannedReason='SAM259215: Not scanned - delayed by the service.')
        self.assertTrue(self.scan(key, scanResultType='Not Scanned', scanResultDetails=delay))
        pending, = self.catalog.listing()['sources']
        self.assertEqual((pending['status'], pending['revision']), ('Quarantined', uploaded['revision']))
        self.assertNotIn('proof', self.state['sources'][key]['files'][0])
        self.assertFalse(self.state['retired'])
        self.assertTrue(self.scan(key))
        self.assertEqual(self.state['sources'][key]['status'], 'Scan complete')
        conflict = dict(delay, sha256=hashlib.sha256(PNG).hexdigest(), malwareNamesFound=[])
        self.assertTrue(self.scan(key, scanResultDetails=conflict))
        self.assertEqual(self.state['sources'][key]['status'], 'Rejected')
        self.assertNotIn('proof', self.state['sources'][key]['files'][0])
        self.assertTrue(self.state['retired'])

    def test_exact_upload_and_event(self):
        from fastapi import HTTPException
        from fde.onboarding import Authorization, SourceCommand

        self.assertEqual(self.catalog.listing()['sources'], [])
        with self.assertRaises(HTTPException):
            self.catalog.authorize(Authorization(provider='folder', authorize_sample=True))
        content = b'Class,Days\nStandard,35\n'
        key, revision = self.draft([('Files/one.csv', content), ('Files/two.csv', content)])
        self.as_user(self.other)
        with self.assertRaises(HTTPException):
            self.catalog.upload_size(key, revision, 0)
        self.as_user(self.member)
        with self.assertRaises(HTTPException):
            self.catalog.quarantine(key, revision, 0, content[:-1]+b'x')
        self.assertFalse(self.copies)
        first = self.catalog.quarantine(key, revision, 0, content)
        self.assertFalse(self.scan(key, eTag='old'))
        self.assertTrue(self.scan(key))
        second = self.catalog.quarantine(key, first['revision'], 1, content)
        self.assertEqual(second['status'], 'Quarantined')
        self.assertNotIn('copy', second['files'][0])
        self.catalog.change(key, 'pause', SourceCommand(revision=second['revision']))
        self.scan(key, 1)
        row, = self.catalog.listing()['sources']
        self.assertEqual(row['status'], 'Paused')
        result = self.catalog.change(key, 'resume', SourceCommand(revision=row['revision']))
        self.assertEqual(result['status'], 'Scan complete')
        self.assertFalse(result['searchable'])
        self.scan(key, 1, scanResultDetails={})
        self.assertEqual(self.catalog.listing()['sources'][0]['status'], 'Rejected')

    def test_independent_azure_approval(self):
        from fastapi import HTTPException
        from fde.onboarding import SourceCommand

        self.as_user(self.manager)
        key, revision = self.draft([('Files/network.png', PNG)], shared=True)
        review = SourceCommand(revision=revision, reviewed=True)
        with self.assertRaises(HTTPException):
            self.catalog.change(key, 'approve', review)
        self.as_user(self.admin)
        approval, = self.catalog.listing()['approvals']
        self.assertNotIn('files', approval)
        self.assertEqual(approval['group_object_id'], self.group)
        with patch.dict(self.catalog.groups, platform=str(uuid4())):
            stale, = self.catalog.listing()['approvals']
            self.assertEqual(stale['actions'], ('return',))
            self.assertNotIn('group_object_id', stale)
            self.assertIsNone(stale['folder']['group'])
            with self.assertRaises(HTTPException):
                self.catalog.change(key, 'approve', review)
        approved = self.catalog.change(key, 'approve', review)
        self.as_user(self.manager)
        self.catalog.quarantine(key, approved['revision'], 0, PNG)
        self.scan(key)
        with self.assertRaises(HTTPException):
            self.catalog.authorized(self.state, self.member, key)

    def pipeline(self, *, read_pdf=False):
        from fde.azure_library import AzureLibrary, IngestionWorker
        from fde.azure_storage import Copies

        index = AsyncMock()
        index.service = 'synthetic-search'
        index.records = []
        published = {}

        async def write(scope, records, *, authorize):
            await authorize()
            index.records = records
            published[scope.name] = records
            return len(records)

        async def retrieve(scope, question, *, acl, source, authorize, probe_id=None):
            await authorize()
            return [item['id'] for item in published[scope.name] if (item['acl'], item['source']) == (acl, source)
                    and (probe_id is None or item['id'] == probe_id)]

        def analyzer(scan):
            async def analyze(path, data, *, image_kind):
                await ingestion.screen_file(path, data, scan, image_kind=image_kind)
                if read_pdf and path.endswith('.pdf'):
                    import io
                    import pypdf

                    pages = pypdf.PdfReader(io.BytesIO(data), strict=True).pages
                    contents = [dict(kind='document', startPageNumber=number, endPageNumber=number, markdown=page.extract_text())
                                for number, page in enumerate(pages, 1)]
                    return ingestion.FileAnalysis(self.auth.tenant, path, hashlib.sha256(data).hexdigest(),
                                                  'prebuilt-documentSearch', '2025-11-01', contents)
                return ingestion.FileAnalysis(self.auth.tenant, path, hashlib.sha256(data).hexdigest(),
                                              'prebuilt-documentSearch', '2025-11-01', [dict(kind='document',
                                              startPageNumber=1, endPageNumber=1, markdown='Keep daily backups for 43 days.')])
            return SimpleNamespace(tenant=self.auth.tenant, analyze=analyze)

        index.write_documents.side_effect = write
        index.verify_documents.side_effect = lambda scope, records, authorize: len(published[scope.name])
        index.retrieve.side_effect = retrieve
        analysis = Copies(self, self.partition, kind='analysis')
        return AzureLibrary(self.catalog, analysis, index), IngestionWorker(self.catalog, analysis, index, analyzer, self.topic)

    def test_many_libraries_and_collections_remain_owner_scoped(self):
        from fde.onboarding import Authorization

        for number in range(21):
            self.catalog.authorize(Authorization(provider='folder', authorize_sample=False))
            self.catalog.remember(self.member, f'Guide {number}', {'learn':0})
        self.assertEqual(len(self.catalog.listing()['sources']), 21)
        self.assertEqual(len(self.catalog.saved(self.member)), 21)
        self.as_user(self.other)
        self.assertFalse(self.catalog.listing()['sources'] or self.catalog.saved(self.other))

    async def test_publication_and_chat_ignore_legacy_daily_limits(self):
        from fde import dialogue
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        learn = AsyncMock(side_effect=RuntimeError('synthetic lookup failure'))
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=learn, collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        data = b'Name,Days\nDaily,31\n'
        for legacy in (False, True):
            if legacy:
                self.state['limits'] = dict(revision=1, uploads=0, publications=0, retrievals=0)
            key, revision = self.draft([('Files/test.csv', data)])
            self.catalog.quarantine(key, revision, 0, data)
            self.scan(key)
            await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
            await worker.process(self.queue.pop())
            await library.maintain()
            self.assertEqual(self.state['sources'][key]['status'], 'Ready')
        ask = dialogue.Ask(question='Test', sources={'learn':0}, learn_topic='Azure Backup')
        turn = (await chat.submit(self.member, ask))['id']
        await chat.turns[turn].task
        result = await chat.read(self.member, turn)
        learn.assert_awaited_once()
        self.assertEqual(result['failed'][0]['reason'], 'learn_failed')
        self.assertNotIn('usage', self.state)
        self.as_user(self.admin)
        self.assertTrue({'budget', 'remaining'}.isdisjoint(self.catalog.listing()))
        self.assertNotIn('uploads_remaining', self.catalog.processing_status())

    async def test_missing_worker_or_analyzer_blocks_copy_not_reads(self):
        from fastapi import HTTPException
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = pdf()
        key, revision = self.draft([('Files/example.pdf', data)])
        for field in ('online', 'ingestion', 'receipts', 'documents'):
            with patch.dict(self.ready, {field:False}), self.assertRaises(HTTPException) as failure:
                self.catalog.upload_size(key, revision, 0)
            self.assertEqual(failure.exception.status_code, 503)
        with patch.dict(self.ready, documents=False), self.assertRaises(HTTPException):
            self.catalog.quarantine(key, revision, 0, data)
        self.assertFalse(self.copies)
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        command = SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True)
        with patch.dict(self.ready, ingestion=False), self.assertRaises(HTTPException):
            await library.publish(key, command)
        with patch.dict(self.state['scan_check'], status='rejected'), self.assertRaises(HTTPException):
            await library.publish(key, command)
        self.assertFalse(self.state['sources'][key].get('job'))
        self.assertFalse(self.queue)
        await library.publish(key, command)
        await worker.process(self.queue.pop())
        await library.maintain()
        with patch.dict(self.ready, online=False), patch.dict(self.state['scan_check'], status='rejected'):
            ready, = library.choices(self.member)
            self.assertIn('43 days', library.preview(self.member, key, ready['revision'])['text'])

    async def test_worker_reports_actual_queue_and_analyzer_results(self):
        _, worker = self.pipeline()
        self.receive = Mock(return_value=None)
        self.report_worker = Mock()
        analyzer = AsyncMock()

        async def verify(name):
            if name == ingestion.DOCUMENT_SEARCH:
                raise ingestion.IngestionError('analysis_configuration')

        analyzer.verify_models.side_effect = verify
        worker.analyzer_factory = lambda scan: analyzer
        await worker.consume('ingestion')
        with self.assertLogs('fde.publication', 'INFO') as captured:
            await worker.heartbeat()
        self.assertEqual([record.getMessage() for record in captured.records],
                         ['heartbeat ingestion=True busy=False documents=False photos=True'])
        self.report_worker.assert_called_with(self.catalog.worker_key, ingestion=True, receipts=False, documents=False, photos=True, busy=False)
        await worker.consume('scan-results')
        await worker.heartbeat()
        self.report_worker.assert_called_with(self.catalog.worker_key, ingestion=True, receipts=True, documents=False, photos=True, busy=False)
        worker.polled['ingestion'] = time.time()-180
        worker.busy_until = time.time()+600
        await worker.heartbeat()
        self.report_worker.assert_called_with(self.catalog.worker_key, ingestion=True, receipts=True, documents=False, photos=True, busy=True)
        worker.polled['scan-results'] = time.time()-180
        await worker.heartbeat()
        self.assertFalse(self.report_worker.call_args.kwargs['receipts'])
        analyzer.analyze.assert_not_awaited()
        self.report_worker.side_effect = TimeoutError('private details')
        with self.assertNoLogs('fde.publication', 'INFO'), self.assertRaises(TimeoutError):
            await worker.heartbeat()

    async def test_publication_log_is_bounded_and_excludes_source_and_exception_data(self):
        from contextlib import ExitStack, redirect_stderr
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from fde.azure_runtime import events, publication_logging
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = b'Name,Days\nPrivate,31\n'
        key, revision = self.draft([('Files/private.csv', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        directory = Path(self.enterContext(TemporaryDirectory()))
        console = io.StringIO()
        previous = (events.level, events.propagate, list(events.handlers))
        with patch.dict(os.environ, WEBSITE_INSTANCE_ID='private-instance'), redirect_stderr(console), ExitStack() as stack:
            publication_logging(stack, 'worker', directory)
            handler = events.handlers[-1]
            self.assertEqual((handler.maxBytes, handler.backupCount), (1024*1024, 1))
            self.assertFalse(events.propagate)
            row = self.state['sources'][key]
            await library.publish(key, SourceCommand(revision=row['revision'], reviewed=True))
            job = self.queue.pop()
            with patch.object(worker.index, 'write_documents', side_effect=ingestion.IngestionError('private_service_detail')):
                await worker.process(job)
            self.assertEqual(self.state['sources'][key]['files'][0]['reason'], 'index_write_failed')
        self.assertEqual(previous, (events.level, events.propagate, events.handlers))
        lines = (directory/'fde.log').read_text()
        self.assertEqual(lines, console.getvalue())
        self.assertIn('FDE role=worker startup', lines)
        self.assertIn('publication stage=index_write status=failed reason=index_write_failed', lines)
        for forbidden in ('private', key, job, hashlib.sha256(data).hexdigest()):
            self.assertNotIn(forbidden, lines.lower())

    async def test_overdue_scan_never_releases_an_upload(self):
        from fastapi import HTTPException
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        key, revision = self.draft([('Files/image.png', PNG)])
        uploaded = self.catalog.quarantine(key, revision, 0, PNG)
        self.assertFalse(uploaded['scan_delayed'])
        with patch('fde.azure_catalog.time', return_value=time.time()+650):
            pending, = self.catalog.listing()['sources']
            self.assertTrue(pending['scan_delayed'])
            self.assertEqual(pending['status'], 'Quarantined')
            with self.assertRaises(HTTPException):
                await library.publish(key, SourceCommand(revision=pending['revision'], reviewed=True))
        self.assertFalse(self.queue)
        self.receive = Mock(return_value=('scan-results', str(uuid4()), 'receipt', '{}', 5))
        self.acknowledge = Mock()
        with patch.object(self.catalog, 'record_event', side_effect=ingestion.IngestionError('catalog_unavailable')):
            with self.assertRaisesRegex(ingestion.IngestionError, 'catalog_unavailable'):
                await worker.consume('scan-results')
        self.acknowledge.assert_not_called()
        self.assertTrue(self.scan(key))
        self.assertEqual(self.state['sources'][key]['status'], 'Scan complete')

    async def test_scan_receipt_is_not_acknowledged_on_invalid_catalog_response(self):
        _, worker = self.pipeline()
        key, revision = self.draft([('Files/test.png', PNG)])
        self.catalog.quarantine(key, revision, 0, PNG)
        ref = self.state['sources'][key]['files'][0]['copy']
        payload = dict(blobUri=f'https://synthetic.blob.core.windows.net/originals/{self.partition}/'+ref['key'],
                       eTag='0x123', scanResultType='Malicious')
        event = dict(topic=self.topic, eventType='Microsoft.Security.MalwareScanningResult', dataVersion='1.0', data=payload)
        receipt = ('scan-results', str(uuid4()), 'receipt', json.dumps([event]), 14)
        self.receive = Mock(return_value=receipt)
        self.acknowledge = Mock()
        for failure in (ValueError, KeyError, AttributeError, TypeError):
            with patch.object(self.catalog, 'transaction', side_effect=failure), self.assertRaises(failure):
                await worker.consume('scan-results')
        self.acknowledge.assert_not_called()
        self.assertTrue(await worker.consume('scan-results'))
        self.acknowledge.assert_called_once_with(receipt)
        self.assertEqual(self.state['sources'][key]['status'], 'Rejected')
        for invalid in ('{', 'not-base64', json.dumps(dict(event, data={})), json.dumps([event, event])):
            self.acknowledge.reset_mock()
            self.receive.return_value = (*receipt[:3], invalid, 2)
            with self.assertRaisesRegex(ingestion.IngestionError, 'unexpected_scan_source'):
                await worker.consume('scan-results')
            self.acknowledge.assert_not_called()
            self.receive.return_value = (*receipt[:3], invalid, 3)
            self.assertTrue(await worker.consume('scan-results'))
            self.acknowledge.assert_called_once()

    async def test_scan_result_can_precede_the_catalog_commit(self):
        import base64

        _, worker = self.pipeline()
        data = b'Class,Days\nTest,31\n'
        key, revision = self.draft([('Files/test.csv', data)])
        transfer = self.originals.reserve(self.state, key, self.state['sources'][key]['version'], [len(data)])
        ref = self.originals.store(key, transfer['version'], data, transfer=transfer)
        payload = dict(blobUri=f'https://synthetic.blob.core.windows.net/originals/{self.partition}/'+ref['key'],
                       eTag='0x123', scanResultType='No threats found', scanResultDetails={'sha256':ref['digest']})
        event = dict(topic=self.topic, eventType='Microsoft.Security.MalwareScanningResult', dataVersion='1.0', data=payload)
        encoded = base64.b64encode(json.dumps(event).encode()).decode()
        self.receive = Mock(side_effect=lambda queue: (queue, str(uuid4()), 'receipt', encoded, 17))
        self.acknowledge = Mock()
        self.assertFalse(await worker.consume('scan-results'))
        self.acknowledge.assert_not_called()
        with patch('fde.azure_storage.time', return_value=transfer['expires']+1):
            self.assertFalse(self.originals.in_progress(self.state, ref['key']))
        self.assertFalse(self.originals.in_progress(self.state, ref['key']+'extra'))
        with patch.object(self.originals, 'reserve', return_value=transfer), patch.object(self.originals, 'store', return_value=ref):
            self.catalog.quarantine(key, revision, 0, data)
        self.assertTrue(await worker.consume('scan-results'))
        self.acknowledge.assert_called_once()
        self.assertEqual(self.state['sources'][key]['status'], 'Scan complete')
        self.assertFalse(self.catalog.listing()['sources'][0]['searchable'])

    async def test_restart_reclaims_only_uncommitted_originals(self):
        from fastapi import HTTPException

        library, _ = self.pipeline()
        key, revision = self.draft([('Files/test.png', PNG)])
        with patch.object(self.originals, 'commit', side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.catalog.quarantine(key, revision, 0, PNG)
        abandoned, = self.state['staging'].values()
        orphan, = self.copies
        self.assertNotIn('test.png', str(abandoned))
        self.assertNotIn('staging', str(self.catalog.listing()))
        self.catalog.quarantine(key, revision, 0, PNG)
        published = self.state['sources'][key]['files'][0]['copy']
        self.assertEqual(len(self.copies), 2)
        await library.maintain()
        self.assertEqual(len(self.copies), 2)
        with patch('fde.azure_storage.time', return_value=abandoned['expires']+1):
            with patch.dict(self.copy_metadata[orphan], fde_transfer='another'), self.assertRaises(ingestion.IngestionError):
                await library.maintain()
            self.assertEqual(len(self.copies), 2)
            with self.assertRaises(HTTPException):
                self.originals.commit(self.state, abandoned, [published])
        with patch('fde.azure_storage.time', return_value=abandoned['expires']+62):
            await library.maintain()
        self.assertFalse(self.state['staging'])
        self.assertNotIn(orphan, self.copies)
        self.assertEqual(self.originals.read(published, len(PNG)), PNG)
        self.assertTrue(self.scan(key))

    async def test_abandoned_analysis_is_recovered_only_by_worker(self):
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = b'Name,Days\nDaily,31\n'
        key, revision = self.draft([('Files/data.csv', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        with patch.object(worker.analysis, 'commit', side_effect=TimeoutError):
            await worker.process(self.queue.pop())
        row = self.state['sources'][key]
        self.assertEqual(row['status'], 'Processing failed')
        self.assertEqual(row['files'][0]['reason'], 'analysis_store_failed')
        self.assertFalse(row.get('analysis'))
        abandoned, = self.state['staging'].values()
        self.assertEqual(abandoned['kind'], 'analysis')
        self.assertEqual(len(self.copies), 2)
        with patch('fde.azure_storage.time', return_value=abandoned['expires']+1):
            await library.maintain()
            self.assertEqual(len(self.copies), 2)
            worker.purge_analysis()
        self.assertFalse(self.state['staging'])
        self.assertEqual(self.originals.read(row['files'][0]['copy'], len(data)), data)
        await library.publish(key, SourceCommand(revision=row['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        with self.assertLogs('fde.publication', 'INFO') as captured:
            await library.maintain()
        self.assertEqual(captured.records[-1].getMessage(), 'publication stage=finalization status=ready')
        self.assertEqual(self.state['sources'][key]['status'], 'Ready')
        self.assertFalse(self.state['staging'])

    async def test_readback_failure_or_pause_prevents_a_publication_receipt(self):
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        key, revision = self.draft([('Files/test.pdf', pdf())])
        self.catalog.quarantine(key, revision, 0, pdf())
        self.scan(key)
        row = self.state['sources'][key]
        await library.publish(key, SourceCommand(revision=row['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        library.index.verify_documents.side_effect = lambda scope, records, authorize: 0
        with self.assertLogs('fde.publication', 'WARNING') as captured:
            await library.maintain()
        self.assertEqual(captured.records[-1].getMessage(), 'publication stage=index_readback status=failed reason=index_readback_failed')
        status, = self.catalog.listing()['sources']
        self.assertEqual(status['status'], 'Processing failed')
        self.assertEqual(status['files'][0]['reason'], 'index_readback_failed')
        self.assertNotIn('search', status)
        library.index.retrieve.assert_not_awaited()

        def pause(scope, records, authorize):
            self.catalog.change(key, 'pause', SourceCommand(revision=self.state['sources'][key]['revision']))
            return len(records)

        await library.publish(key, SourceCommand(revision=status['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        library.index.verify_documents.side_effect = pause
        await library.maintain()
        status, = self.catalog.listing()['sources']
        self.assertEqual(status['status'], 'Paused')
        self.assertNotIn('search', status)
        library.index.retrieve.assert_not_awaited()

    async def test_expiry_after_last_probe_prevents_ready(self):
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = pdf()
        key, revision = self.draft([('Files/test.pdf', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        retrieve = library.index.retrieve.side_effect

        async def expire(*args, **kwargs):
            hits = await retrieve(*args, **kwargs)
            if kwargs['acl'] == 'denied':
                self.state['sources'][key]['deadline'] = int(time.time())-1
            return hits

        library.index.retrieve.side_effect = expire
        await library.maintain()
        self.assertEqual(library.index.retrieve.await_count, 3)
        row = self.state['sources'][key]
        self.assertEqual(row['status'], 'Processing failed')
        self.assertEqual(row['files'][0]['reason'], 'publication_timeout')
        self.assertNotIn('receipt', row)
        self.assertFalse(library.choices(self.member))

    async def test_late_indexing_worker_cannot_supersede_new_lease(self):
        from fastapi import HTTPException
        from fde.azure_library import fail
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = pdf()
        key, revision = self.draft([('Files/test.pdf', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        job = self.queue.pop()
        original = library.index.write_documents.side_effect
        leases = []

        async def delayed(scope, records, *, authorize):
            await authorize()
            expired = self.state['sources'][key]['lease']
            with patch('fde.azure_library.time', return_value=expired+1):
                replacement, _ = worker.claim(job)
            leases.extend([expired, replacement['lease']])
            return len(records)

        library.index.write_documents.side_effect = delayed
        await worker.process(job)
        old, current = leases
        self.assertGreater(current, old)
        with self.assertNoLogs('fde.publication'):
            fail(self.catalog, job, 'processing_failed', lease=old)
            fail(self.catalog, job, 'publication_failed')
        row = self.state['sources'][key]
        self.assertEqual((row['status'], row['job'], row['lease']), ('Indexing', job, current))
        with self.assertRaises(HTTPException):
            worker.stage(job, 'Verifying', expected_lease=old, lease=0)
        library.index.write_documents.side_effect = original
        with patch('fde.azure_library.time', return_value=current+1):
            await worker.process(job)
        fail(self.catalog, job, 'processing_failed', lease=current)
        fail(self.catalog, job, 'search_binding_changed', lease=0)
        self.assertEqual(self.state['sources'][key]['status'], 'Verifying')
        await library.maintain()
        self.assertEqual(self.state['sources'][key]['status'], 'Ready')
        self.assertFalse(self.queue)

    async def test_paused_worker_stops_between_indexing_batches(self):
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = pdf()
        key, revision = self.draft([('Files/test.pdf', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        events = []

        async def write(scope, records, *, authorize):
            await authorize()
            events.append('first')
            self.catalog.change(key, 'pause', SourceCommand(revision=self.state['sources'][key]['revision']))
            await authorize()
            events.append('second')
            return len(records)

        library.index.write_documents.side_effect = write
        await worker.process(self.queue.pop())
        self.assertEqual(events, ['first'])
        self.assertEqual(self.state['sources'][key]['status'], 'Paused')
        self.assertFalse(library.choices(self.member))
        library.index.bind.assert_not_awaited()

    async def test_pilot_upload_to_verified_evidence_without_scan_receipts(self):
        from fastapi import HTTPException
        from fde.azure_catalog import AzureCatalog
        from fde.azure_library import AzureLibrary
        from fde.onboarding import SourceCommand

        defender = self.catalog
        data = pdf()
        old, revision = self.draft([('Files/prior.pdf', data)])
        defender.quarantine(old, revision, 0, data)
        self.state.pop('scan_check')
        self.ready['receipts'] = False
        self.catalog = AzureCatalog(self, self.originals, self.auth, groups=defender.groups,
                                    pipeline='cloud-test', scan_mode='pilot')
        library, worker = self.pipeline()
        self.assertFalse(await worker.consume('scan-results'))
        self.assertFalse(self.catalog.files_eligible(self.state['sources'][old]))
        listing = self.catalog.listing()
        self.assertFalse(listing['scan_required'])
        self.assertEqual(listing['sources'][0]['status'], 'Refresh required')
        self.assertNotIn('files', listing['sources'][0])
        key, revision = self.draft([('Files/test.pdf', data)])
        self.assertEqual(self.catalog.upload_size(key, revision, 0), len(data))
        with self.assertRaises(HTTPException):
            self.catalog.quarantine(key, revision, 0, data+b'changed')
        uploaded = self.catalog.quarantine(key, revision, 0, data)
        self.assertEqual(uploaded['status'], 'Ready to process')
        entry, = self.state['sources'][key]['files']
        self.assertEqual(entry['state'], 'Uploaded')
        self.assertNotIn('proof', entry)
        request = SourceCommand(revision=uploaded['revision'], reviewed=True)
        with patch.dict(entry['copy'], etag='different'), self.assertRaises(HTTPException):
            await library.publish(key, request)
        with self.assertRaises(HTTPException):
            await AzureLibrary(defender, library.analysis, library.index).publish(key, request)
        await library.publish(key, request)
        job, = self.queue
        await worker.process(job)
        await library.verify_job(job)
        choice, = library.choices(self.member)
        self.assertFalse(library.choices(self.other))
        self.assertFalse(AzureLibrary(defender, library.analysis, library.index).choices(self.member))
        previous = next(item for item in defender.listing()['sources'] if item['id'] == key)
        self.assertEqual(previous['sync_status'], 'File policy changed')
        self.assertFalse(previous['searchable'])
        library.index.inspect_index.side_effect = lambda scope: dict(name=scope.name, fields=[])
        report = await library.graph_status(self.member, key, choice['revision'])
        self.assertFalse(report['enabled'] or report['modes'] or report.get('can_export'))
        result = await library.search_knowledge(self.member, {key:choice['revision']}, 'daily backups')
        self.assertEqual(result['citations'][0]['location'], 'p. 1')
        self.assertEqual(self.state['sources'][old]['status'], 'Quarantined')

    async def test_azure_document_to_verified_evidence(self):
        from fastapi import HTTPException
        from fde.onboarding import ConnectorPolicy, SourceCommand

        library, worker = self.pipeline()
        data = pdf()
        key, revision = self.draft([('Files/test.pdf', data)])
        uploaded = self.catalog.quarantine(key, revision, 0, data)
        with self.assertRaises(HTTPException):
            await library.publish(key, SourceCommand(revision=uploaded['revision'], reviewed=True))
        library.index.prepare.assert_not_awaited()
        self.scan(key)
        request = SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True)
        await library.publish(key, request)
        job, = self.queue
        self.assertRegex(job, '^[a-f0-9]{32}$')
        await worker.process(job)
        self.assertEqual(self.state['sources'][key]['status'], 'Verifying')
        self.assertFalse(library.choices(self.member))
        await worker.process(job)
        library.index.write_documents.assert_awaited_once()
        await library.verify_job(job)
        self.assertEqual(library.index.retrieve.await_count, 3)
        choice, = library.choices(self.member)
        self.assertFalse(library.choices(self.other))
        pin = {key: choice['revision']}
        result = await library.search_knowledge(self.member, pin, 'daily backups')
        citation, = result['citations']
        self.assertEqual((citation['location'], citation['path']), ('p. 1', 'Files/test.pdf'))
        self.assertIn('43 days', citation['text'])
        self.assertEqual(library.original(self.member, key, pin[key], 0)[1], data)
        library.index.retrieve = AsyncMock(return_value=['unknown-id'])
        result = await library.search_knowledge(self.member, pin, 'daily backups')
        self.assertTrue(result['failed'])
        self.assertFalse(result['citations'])
        self.as_user(self.admin)
        self.catalog.set_policy(ConnectorPolicy(revision=1, personal_sources=False))
        with self.assertRaises(HTTPException):
            library.original(self.member, key, pin[key], 0)
        with self.assertRaises(HTTPException):
            await library.search_knowledge(self.member, pin, 'backups')

    async def test_pdf_publication_across_separate_search_identities(self):
        import httpx
        import re
        from fastapi import HTTPException
        from fde.enterprise import sample_pdf
        from fde.foundry_index import FoundryIndex
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline(read_pdf=True)
        data = sample_pdf(verification=True)
        marker, = re.findall(r'FDE-[0-9A-F]{10}', data.decode('latin1'))
        key, revision = self.draft([('Files/Atlas.pdf', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        row = self.state['sources'][key]
        scope = self.catalog.scope(row)
        definitions, passages, uploads, filters = {}, {}, [], []

        def handle(request):
            self.assertEqual(request.url.host, 'example-search.search.windows.net')
            self.assertEqual(dict(request.url.params), {'api-version':'2026-10-01'})
            self.assertNotIn('api-key', request.headers)
            path = request.url.path
            body = json.loads(request.content) if request.content else None
            if path.endswith('/docs/search.index'):
                self.assertEqual((request.method, request.headers['authorization']), ('POST', 'Bearer ingestion'))
                self.assertEqual(path, f"/indexes('{scope.name}')/docs/search.index")
                uploads.append([item['id'] for item in body['value']])
                results = []
                for item in body['value']:
                    self.assertEqual(item['acl'], scope.acl)
                    self.assertEqual(item.pop('@search.action'), 'upload')
                    self.assertEqual(len(item.pop('vector')), 2)
                    busy = len(uploads) == 1 and marker in item['content']
                    if not busy:
                        passages[item['id']] = item
                    results.append(dict(key=item['id'], status=not busy, statusCode=503 if busy else 201))
                return httpx.Response(207 if len(uploads)==1 else 200, json=dict(value=results[::-1]))
            if path.endswith('/docs/search'):
                self.assertEqual((request.method, request.headers['authorization']), ('POST', 'Bearer retrieval'))
                self.assertEqual(path, f'/indexes/{scope.name}/docs/search')
                fields = body['select'].split(',')
                self.assertNotIn('content', fields)
                self.assertNotIn('vector', fields)
                return httpx.Response(200, json=dict(value=[{field:item[field] for field in fields} for item in passages.values()]))
            if path.endswith('/retrieve'):
                self.assertEqual((request.method, request.headers['authorization']), ('POST', 'Bearer retrieval'))
                self.assertEqual(path, f"/knowledgebases('{scope.name}')/retrieve")
                params, = body['knowledgeSourceParams']
                self.assertEqual(params['knowledgeSourceName'], scope.name)
                self.assertTrue(params['alwaysQuerySource'] and params['failOnError'])
                filters.append(params['filterAddOn'])
                expected = f"scope eq '{scope.name}' and source eq '{key}' and version eq {scope.version} and acl eq '{scope.acl}'"
                probe = len(filters) <= 3
                if probe:
                    expected += f" and id eq '{uploads[0][0]}'"
                    self.assertEqual(body['retrievalReasoningEffort'], {'kind':'minimal'})
                    self.assertIn('intents', body)
                    hits = [passages[uploads[0][0]]] if filters[-1] == expected else []
                else:
                    self.assertEqual(body['retrievalReasoningEffort'], {'kind':'medium'})
                    self.assertIn('messages', body)
                    self.assertEqual(filters[-1], expected)
                    hits = list(passages.values())
                activities = [] if probe else [dict(id=0, type='modelQueryPlanning')]
                step = len(activities)
                activities.append(dict(id=step, type='searchIndex', knowledgeSourceName=scope.name, count=len(hits)))
                references = [dict(id=str(number), type='searchIndex', docKey=item['id'], activitySource=step, sourceData=item)
                              for number,item in enumerate(hits)]
                return httpx.Response(200, json=dict(activity=activities,
                    response=[dict(role='assistant', content=[dict(type='text', text=json.dumps(hits))])], references=references))
            self.assertEqual(request.headers['authorization'], 'Bearer configuration')
            self.assertIn(path, [f"/{kind}('{scope.name}')" for kind in ('indexes', 'knowledgesources', 'knowledgebases')])
            if request.method == 'PUT':
                self.assertEqual(request.headers['if-none-match'], '*')
                self.assertNotIn(path, definitions)
                self.assertEqual(body['name'], scope.name)
                definitions[path] = body
                return httpx.Response(201, json=body)
            self.assertEqual(request.method, 'GET')
            return httpx.Response(200, json=definitions[path], headers={'etag':'"v1"'}) if path in definitions else httpx.Response(404)

        def credential(name):
            return SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token=name)))

        embeddings = AsyncMock()
        embeddings.create.return_value.data = [SimpleNamespace(index=number, embedding=[0.1, 0.4]) for number in range(2)]
        worker.index = FoundryIndex('example-search', 'example-model', configuration=None, reader=None, writer=credential('ingestion'),
                                    embeddings=embeddings, dimensions=2, transport=httpx.MockTransport(handle))
        library.index = FoundryIndex('example-search', 'example-model', configuration=credential('configuration'),
                                     reader=credential('retrieval'), writer=None, embeddings=None, dimensions=2,
                                     transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(worker.index.close)
        self.addAsyncCleanup(library.index.close)
        await library.publish(key, SourceCommand(revision=row['revision'], reviewed=True))
        self.assertEqual(len(definitions), 1)
        with patch('fde.foundry_index.asyncio.sleep', new_callable=AsyncMock):
            await worker.process(self.queue.pop())
        self.assertEqual(self.state['sources'][key]['status'], 'Verifying')
        self.assertEqual(uploads[1], uploads[0][1:])
        embeddings.create.assert_awaited_once()
        self.assertFalse(library.choices(self.member))
        await library.maintain()
        self.assertEqual(len(definitions), 3)
        self.assertEqual(len(filters), 3)
        choice, = library.choices(self.member)
        selection = {key:choice['revision']}
        self.catalog.remember(self.member, 'Trial', selection)
        question = 'What is the verification code?'
        answer = await library.search_knowledge(self.member, selection, question)
        page, = [citation for citation in answer['citations'] if marker in citation['text']]
        self.assertEqual(page['location'], 'p. 2')
        command = SourceCommand(revision=choice['revision'], reviewed=True)
        self.assertTrue((await library.recheck_index(self.member, key, command))['verified'])
        definitions[f"/knowledgebases('{scope.name}')"]['knowledgeSources'].append(dict(name='unexpected'))
        self.assertFalse((await library.recheck_index(self.member, key, command))['verified'])
        self.assertFalse(self.catalog.saved(self.member))
        with self.assertRaises(HTTPException):
            await library.search_knowledge(self.member, selection, question)
        self.assertEqual(len(filters), 4)
        with self.assertRaises(HTTPException) as blocked:
            await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        self.assertEqual(blocked.exception.status_code, 503)
        self.assertEqual(self.state['sources'][key]['files'][0]['reason'], 'search_binding_changed')
        self.assertFalse(self.queue)
        self.assertEqual(len(uploads), 2)
        embeddings.create.assert_awaited_once()

    async def test_pinned_learn_guide_uses_private_terms_only_after_fetch(self):
        from fastapi import HTTPException
        from fde import dialogue

        library, _ = self.pipeline()
        session = AsyncMock()
        markdown = '# Azure routes\n\nUser-defined routes override the default route for a subnet.\n\n'
        markdown += 'System routes connect the subnets of a virtual network.\n\n'
        session.call_tool.return_value = SimpleNamespace(isError=False, content=[SimpleNamespace(text=markdown)])
        model = AsyncMock()
        model.generate.return_value = dialogue.GroundedAnswer(claims=[
            dialogue.Claim(text='A route applies to the subnet.', citation=1, quote='User-defined routes')]), 6
        chat = dialogue.Dialogue(library, learn=dialogue.LearnReader(session), model=model, collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        topic = 'Virtual network routing'
        options = chat.options(self.member)
        self.assertEqual(options['guides'][topic], dialogue.documentation.ROUTING_ARTICLE)
        self.assertEqual(set(options['topics']), set(options['guides']))
        self.assertTrue(all(dialogue.documentation.is_guide_url(url) for url in options['guides'].values()))
        session.call_tool.assert_not_awaited()
        collection = dialogue.Collection(name='Networking', sources={'learn':0}, learn_topic=topic)
        chat.save(self.member, collection)
        self.assertEqual(chat.options(self.member)['collections'], [collection.model_dump()])
        self.assertFalse(chat.options(self.other)['collections'])
        with self.assertRaises(HTTPException):
            chat.save(self.member, collection.model_copy(update=dict(learn_topic='other')))
        chat.save(self.member, collection.model_copy(update=dict(learn_topic=None)))
        self.assertNotIn('learn_topic', chat.options(self.member)['collections'][0])
        question = 'Can SyntheticNorth use user-defined routes for this subnet?'
        for invalid in (question, 'https://example.invalid/file', dialogue.GUIDES[topic]):
            with self.assertRaises(HTTPException):
                await chat.submit(self.member, dialogue.Ask(question=question, sources={'learn':0}, learn_topic=invalid))
        session.call_tool.assert_not_awaited()
        turn = await chat.submit(self.member, dialogue.Ask(question=question, sources={'learn':0}, learn_topic=topic))
        await chat.turns[turn['id']].task
        result = await chat.read(self.member, turn['id'])
        self.assertEqual(result['status'], 'answered')
        self.assertEqual(result['citations'][0]['url'], dialogue.GUIDES[topic])
        session.call_tool.assert_awaited_once_with('microsoft_docs_fetch', {'url':dialogue.GUIDES[topic]})
        self.assertNotIn('SyntheticNorth', str(session.call_tool.await_args))
        library.index.retrieve.assert_not_awaited()
        with self.assertRaises(ValueError):
            dialogue.learn_evidence(topic, question, dict(result['citations'][0], url=dialogue.GUIDES['Azure Backup']))

    async def test_many_selected_libraries_are_all_checked_and_searched(self):
        from fastapi import HTTPException
        from fde import dialogue
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        selection = {'learn':0}
        for number in range(7):
            data = f'Policy,Days\nBackup,{number+1}\n'.encode()
            key, revision = self.draft([('Files/rules.csv', data)])
            self.catalog.quarantine(key, revision, 0, data)
            self.scan(key)
            await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
            await worker.process(self.queue.pop())
            await library.maintain()
            selection[key] = self.state['sources'][key]['revision']

        chat = dialogue.Dialogue(library, collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        request = dialogue.Ask(question='Compare backup policies', sources=selection, learn_topic='Azure Backup')
        chat.save(self.member, dialogue.Collection(name='All policies', sources=selection, learn_topic=request.learn_topic))
        self.assertEqual(chat.options(self.member)['collections'][0]['sources'], selection)
        library.index.retrieve.reset_mock()
        turn = (await chat.submit(self.member, request))['id']
        await chat.turns[turn].task
        result = await chat.read(self.member, turn)
        self.assertCountEqual(result['searched'], selection)
        self.assertEqual(library.index.retrieve.await_count, 7)
        self.catalog.change(key, 'pause', SourceCommand(revision=selection[key]))
        with self.assertRaises(HTTPException):
            await chat.submit(self.member, request)
        self.assertEqual(library.index.retrieve.await_count, 7)

    def test_question_images_use_only_authorized_original_bytes(self):
        from fastapi import HTTPException
        from types import SimpleNamespace
        from fde.azure_library import AzureLibrary
        from contextlib import nullcontext

        library = Mock(spec=AzureLibrary)
        library.catalog = Mock()
        library.catalog.transaction.side_effect = lambda: nullcontext({})
        data = b'\x89PNG\r\n\x1a\nsynthetic'
        entry = dict(path='Lab/Diagram.PNG', size=len(data), digest=hashlib.sha256(data).hexdigest(), copy='original')
        row = dict(name='Lab', provider='folder', files=[entry], last_success='now')
        library.catalog.authorized.return_value = row, SimpleNamespace(version=2)
        library.catalog.originals.read.return_value = data
        documents, images = AzureLibrary.question_images(library, self.member, {'lab': 4})
        self.assertFalse(documents)
        citation, media, original = images[0]
        self.assertEqual((citation['position'], citation['version'], media, original), (0, 2, 'image/png', data))
        row['files'].append(dict(path='Lab/Plan.pdf'))
        self.assertEqual(AzureLibrary.question_images(library, self.member, {'lab': 4})[0], {'lab': 4})
        library.catalog.originals.read.return_value = data + b'changed'
        with self.assertRaises(ingestion.IngestionError):
            AzureLibrary.question_images(library, self.member, {'lab': 4})
        library.catalog.originals.read.reset_mock()
        library.catalog.authorized.side_effect = HTTPException(404)
        with self.assertRaises(HTTPException):
            AzureLibrary.question_images(library, self.member, {'lab': 4})
        library.catalog.originals.read.assert_not_called()

    async def test_private_image_turn_uses_original_not_search_or_public_agent(self):
        import base64
        from types import SimpleNamespace
        from fastapi import HTTPException
        from fde import dialogue, model

        key = uuid4().hex
        image = b'\x89PNG\r\n\x1a\nsynthetic pixels'
        item = dict(name='Lab', source=key, position=0, generated=True, kind='vision')
        reader = Mock(side_effect=lambda *_: ({}, [(item, 'image/png', image)]))
        library, research = Mock(graphs=None), AsyncMock()
        client = model.AzureModel.__new__(model.AzureModel)
        client.name = 'fixture'
        client.client = AsyncMock()
        vision = dialogue.VisualAnswer(answer='The request goes through a gateway.', evidence=[
            dialogue.ImageObservation(image=1, observation='An arrow connects client and gateway.')])
        client.client.responses.parse.return_value = SimpleNamespace(status='completed', output_parsed=vision)
        chat = dialogue.Dialogue(library, model=client, collections=Mock(connectors=None), research=research, image_reader=reader)
        self.addAsyncCleanup(chat.close)
        request = dialogue.Ask(question='Explain the diagram', sources={key: 4}, deep_research=True)
        ticket = await chat.submit(self.member, request)
        await chat.turns[ticket['id']].task
        answer = await chat.read(self.member, ticket['id'])
        self.assertEqual(answer['retrieval'], 'vision')
        self.assertEqual(answer['report'], vision.answer)
        options = client.client.responses.parse.await_args.kwargs
        self.assertFalse(options['store'])
        part = options['input'][0]['content'][-1]
        self.assertEqual(part, dict(type='input_image', detail='high', image_url='data:image/png;base64,'+base64.b64encode(image).decode()))
        self.assertNotIn('base64', str(answer))
        self.assertTrue(answer['citations'][0]['generated'])
        library.search_knowledge.assert_not_called()
        research.assert_not_awaited()
        library.resolve.side_effect = HTTPException(404)
        with self.assertRaises(HTTPException):
            await chat.read(self.member, ticket['id'])

    async def test_mixed_image_passes_visual_evidence_only_to_private_synthesis(self):
        from fde import dialogue

        key = uuid4().hex
        image = dict(source=key, name='Lab', position=0, generated=True, kind='vision')
        document = dict(source=key, name='Lab', position=1, generated=False, kind='section', text='Private links only')
        reader = Mock(side_effect=lambda *_: ({key: 1}, [(image, 'image/png', b'synthetic')]))
        library, model = Mock(graphs=None), AsyncMock()
        library.search_knowledge = AsyncMock(side_effect=lambda *_: dict(searched=[key], failed=[], citations=[
            dict(image, text='Discarded OCR'), document]))
        model.vision.return_value = dialogue.VisualAnswer(answer='Visual reading', evidence=[
            dialogue.ImageObservation(image=1, observation='Gateway connects to app')])
        research = AsyncMock(return_value=dict(report='Guidance [MS1:P1]', passages=[dict(ref='MS1:P1',
            title='Backup', url=dialogue.GUIDES['Azure Backup'], quote='Public guidance')]))
        model.generate.side_effect = [(dialogue.ResearchGaps(questions=['Private exceptions?']), 1),
            (dialogue.GroundedAnswer(claims=[dialogue.Claim(text=text, citation=number, quote=text) for number, text in
              enumerate(['Private links only', 'Gateway connects to app', 'Public guidance'], 1)]), 1)]
        chat = dialogue.Dialogue(library, model=model, collections=Mock(connectors=None), research=research, image_reader=reader)
        self.addAsyncCleanup(chat.close)
        ticket = await chat.submit(self.member, dialogue.Ask(question='Compare private paths', sources={key: 1, 'learn': 0},
                                   public_research_question='Explain Azure Backup', deep_research=True))
        await chat.turns[ticket['id']].task
        answer = await chat.read(self.member, ticket['id'])
        self.assertEqual(answer['status'], 'answered')
        self.assertEqual(research.await_args.args, ('Explain Azure Backup',))
        self.assertNotIn('Discarded OCR', str(model.generate.await_args_list))
        self.assertNotIn('synthetic', str(model.generate.await_args_list))
        self.assertEqual(answer['citations'][1]['kind'], 'vision')

    async def test_mixed_image_one_question_routes_only_approved_terms(self):
        from fde import dialogue

        key = uuid4().hex
        prompt = 'Based on this diagram and Microsoft Learn how does the agent traffic egress to the www?'
        image = dict(source=key, name='Lab-X41', position=0, generated=True, kind='vision')
        reader = Mock(side_effect=lambda *_: ({}, [(image, 'image/png', b'image-content')]))
        library, model = Mock(graphs=None), AsyncMock()
        model.vision.return_value = dialogue.VisualAnswer(answer='Diagram alone', evidence=[
            dialogue.ImageObservation(image=1, observation='Lab-X41 shows a Foundry hosted agent')])
        research = AsyncMock(return_value=dict(report='Guidance [MS1:P1]', passages=[dict(ref='MS1:P1',
            title='Routing', url=dialogue.GUIDES['Virtual network routing'], quote='Check the effective routes')]))
        topics = dialogue.LearnTopics(terms=['Azure DevOps', 'Lab-X41', 'hosted agents', 'outbound internet access', 'https://private.invalid'])
        claims = [dialogue.Claim(text='Diagram: Foundry', citation=1, quote='Foundry hosted agent'),
                  dialogue.Claim(text='Check the effective routes', citation=2, quote='effective routes')]
        model.generate.side_effect = [(topics, 1), (dialogue.GroundedAnswer(claims=claims), 1)]
        chat = dialogue.Dialogue(library, model=model, collections=Mock(connectors=None), research=research, image_reader=reader)
        self.addAsyncCleanup(chat.close)
        request = dialogue.Ask(question=prompt, sources={key: 1, 'learn': 0})
        ticket = await chat.submit(self.member, request)
        await chat.turns[ticket['id']].task
        answer = await chat.read(self.member, ticket['id'])
        self.assertEqual(answer['status'], 'answered')
        self.assertEqual(answer['cited'], [key, 'learn'])
        self.assertEqual(answer['question'], prompt)
        self.assertEqual(model.vision.await_args.args[1], prompt)
        self.assertIn('Foundry hosted agent', model.generate.await_args_list[0].args[1])
        self.assertIn('hosted agents, outbound internet access work in Microsoft Foundry', research.await_args.args[0])
        for private in (prompt, key, 'Lab-X41', 'image-content', 'https://private.invalid', 'Azure DevOps'):
            self.assertNotIn(private, str(research.await_args))
        library.search_knowledge.assert_not_called()
        model.generate.side_effect = [(dialogue.LearnTopics(terms=['Lab-X41']), 1)]
        ticket = await chat.submit(self.member, request)
        await chat.turns[ticket['id']].task
        self.assertEqual((await chat.read(self.member, ticket['id']))['status'], 'failed')
        research.assert_awaited_once()

    async def test_astra_mixed_report_preserves_diagram_and_cited_evidence_only(self):
        from fde import dialogue

        key = uuid4().hex
        model = AsyncMock()
        model.name = 'gpt-6.3-astra'
        model.vision.return_value = dialogue.VisualAnswer(answer='Microsoft Foundry hosted agent and Container Apps',
            evidence=[dialogue.ImageObservation(image=1, observation='Synthetic private label shows HTTPS')])
        model.generate.return_value = dialogue.LearnTopics(terms=['Azure Container Apps', 'hosted agents', 'outbound internet access']), 1
        model.compose.return_value = ('**The agent initiates HTTPS.** [LIB1]\n\n## Routing\nCheck routes. [MS3:P2]\n'
            '```fde-topology\n{"title":"Traffic","nodes":[{"id":"app","label":"Agent"},{"id":"api","label":"API"}],'
            '"edges":[{"source":"app","target":"api","label":"HTTPS"}]}\n```')
        research = AsyncMock(return_value=dict(report='Routing [MS3:P1] [MS3:P2]', passages=[
            dict(ref=ref, title='Routes', url=dialogue.GUIDES['Virtual network routing'], quote=text)
            for ref, text in [('MS3:P1', 'Unused excerpt'), ('MS3:P2', 'Check routes')]]))
        reader = lambda *_: ({}, [(dict(source=key, kind='vision', generated=True, name='Lab', position=0), 'image/png', b'png')])
        chat = dialogue.Dialogue(Mock(graphs=None), model=model, collections=Mock(connectors=None), research=research, image_reader=reader)
        self.addAsyncCleanup(chat.close)
        prompt = 'How does the agent reach the internet from this diagram?'
        ticket = await chat.submit(self.member, dialogue.Ask(question=prompt, sources={key:1, 'learn':0}))
        turn = chat.turns[ticket['id']]
        await turn.task
        answer = await chat.read(self.member, turn.id)
        self.assertEqual(answer['status'], 'answered')
        self.assertEqual(answer['retrieval'], 'mixed')
        self.assertIn('## Routing', answer['report'])
        self.assertEqual(answer['views'][0]['edges'][0]['label'], 'HTTPS')
        self.assertEqual([item['ref'] for item in answer['citations']], ['LIB1', 'MS3:P2'])
        self.assertNotIn('Unused excerpt', str(answer))
        self.assertEqual(model.compose.await_args.args[2], [('image/png', b'png')])
        self.assertEqual(json.loads(model.compose.await_args.args[1])['question'], prompt)
        brief = research.await_args.args[0]
        self.assertTrue(brief.startswith('Research Microsoft Foundry'))
        self.assertIn('Grounding with Bing Search', brief)
        self.assertNotIn('Synthetic private label', brief)
        for invalid in ['Unsupported [LIB1] [MS9:P1]', 'Missing library [MS3:P2]', 'Bad URL https://invalid/ [MS3:P2] [LIB1]']:
            model.compose.return_value = invalid
            with self.assertRaises(dialogue.UnverifiedCitation):
                await chat.combined_report(turn, answer['citations'], 'Report', [], '')

    async def test_astra_repairs_egress_report_without_claim_downgrade(self):
        from fde import dialogue

        key = uuid4().hex
        model = AsyncMock()
        model.name = 'gpt-6.3-astra'
        model.vision.return_value = dialogue.VisualAnswer(answer='Microsoft Foundry, local Azure Firewall and Web knowledge base',
            evidence=[dialogue.ImageObservation(image=1, observation='Agent subnet UDR to local firewall')])
        model.generate.return_value = dialogue.LearnTopics(terms=['Microsoft Foundry', 'hosted agents']), 1
        graph = dict(title='Egress', nodes=[dict(id='agent', label='Hosted agent'), dict(id='fw', label='Firewall')],
                     edges=[dict(source='agent', target='fw', label='If effective route applies')])
        draft = 'Direct traffic [LIB1]. Missing [MS99:P1].\n```fde-topology\n' + json.dumps(graph) + '\n```'
        repaired = ('**Local firewall if routed.** [LIB1, MS1:P1]\n\n## Paths\n\n| Path | Inspection |\n|---|---|\n'
                    '| Direct | Conditional [LIB1][MS1:P1] |\n| Bing | Not guaranteed [MS2:P1] |')
        model.compose.side_effect = [draft, repaired, draft, draft]
        report = '## Research\nDirect [MS1:P1] and managed [MS2:P1]'
        research = AsyncMock(return_value=dict(report=report, run=dict(depth='standard', tools=32, timeline=[], timings=[]),
            passages=[dict(ref=ref, title='Routing', url=dialogue.GUIDES['Virtual network routing'], quote=text)
                      for ref, text in [('MS1:P1', 'Conditional'), ('MS2:P1', 'Not guaranteed')]]))
        reader = lambda *_: ({}, [(dict(source=key, kind='vision', generated=True, name='Internal', position=0), 'image/png', b'png')])
        chat = dialogue.Dialogue(Mock(graphs=None), model=model, collections=Mock(connectors=None), research=research, image_reader=reader)
        self.addAsyncCleanup(chat.close)
        request = dialogue.Ask(question='How does the agent reach the web?', sources={key:1, 'learn':0})
        ticket = await chat.submit(self.member, request)
        await chat.turns[ticket['id']].task
        answer = await chat.read(self.member, ticket['id'])
        self.assertEqual(answer['retrieval'], 'mixed')
        self.assertIn('[LIB1] [MS1:P1]', answer['report'])
        self.assertIn('## Paths', answer['report'])
        self.assertEqual(answer['views'][0]['title'], 'Egress')
        self.assertFalse(answer['claims'])
        self.assertEqual(answer['stages']['repair'], 'unknown_reference')
        self.assertEqual(answer['stages']['research_tools'], 32)
        self.assertEqual(json.loads(model.compose.await_args.args[1])['research_report'], report)
        self.assertEqual(model.generate.await_count, 1)
        research.assert_awaited_once()
        self.assertIn('web knowledge sources', research.await_args.args[0])
        self.assertIn('Grounding with Bing Search', research.await_args.args[0])
        follow = await chat.submit(self.member, dialogue.Ask(question='And Bing?', reply_to=ticket['id']))
        await chat.turns[follow['id']].task
        failed = await chat.read(self.member, follow['id'])
        self.assertEqual(failed['status'], 'failed')
        self.assertEqual(failed['stages']['cause'], 'unknown_reference')
        self.assertFalse(failed['claims'] or failed['citations'])
        self.assertNotIn('MS99', str(failed))
        self.assertEqual(json.loads(model.compose.await_args.args[1])['prior_report'], answer['report'])
        self.assertNotIn('Local firewall if routed', str(research.await_args_list))
        self.assertEqual(model.generate.await_count, 2)

    async def test_astra_library_report_keeps_question_and_sources_private(self):
        from fde import dialogue

        key = uuid4().hex
        model = AsyncMock()
        model.name = 'gpt-6.3-astra'
        model.compose.return_value = '**Policy:** Retain for 30 days. [LIB1]'
        library = Mock(graphs=None)
        library.search_knowledge = AsyncMock(return_value=dict(searched=[key], failed=[], citations=[
            dict(name='Lab', source=key, kind='section', text='Retain for 30 days.', generated=False)]))
        hosted = AsyncMock()
        chat = dialogue.Dialogue(library, model=model, collections=Mock(connectors=None), research=hosted)
        self.addAsyncCleanup(chat.close)
        ticket = await chat.submit(self.member, dialogue.Ask(question='What is our lab policy?', sources={key: 1}))
        await chat.turns[ticket['id']].task
        answer = await chat.read(self.member, ticket['id'])
        self.assertEqual(answer['retrieval'], 'library_report')
        self.assertEqual(answer['report'], model.compose.return_value)
        hosted.assert_not_called()

    async def test_mixed_image_repair_retains_only_verified_claims_with_full_coverage(self):
        from fde import dialogue

        key = uuid4().hex
        model = AsyncMock()
        chat = dialogue.Dialogue(Mock(), model=model, collections=Mock(connectors=None))
        self.addAsyncCleanup(chat.close)
        turn = Mock(question='How does outbound traffic flow?', previous=(), graph=None, deep_research=True,
                    sources={key: 1, 'learn': 0})
        evidence = [dict(source=key, kind='vision', text='Hosted agent\n  sends HTTPS', name='Diagram', generated=True),
                    dict(source='learn', kind='guidance', text='Review outbound routes', name='Routing', generated=False)]
        visual = dialogue.Claim(text='HTTPS shown', citation=1, quote='agent sends HTTPS')
        guidance = dialogue.Claim(text='Review routes', citation=2, quote='outbound routes')
        bad = dialogue.Claim(text='Invented next hop', citation=2, quote='NAT Gateway')
        model.generate.side_effect = [(dialogue.GroundedAnswer(claims=[visual, guidance, bad]), 1)]
        claims = await chat.claims(turn, evidence, 'Public report')
        self.assertEqual([item['text'] for item in claims], ['HTTPS shown', 'Review routes'])
        self.assertEqual(claims[0]['quote'], 'agent\n  sends HTTPS')
        model.generate.assert_awaited_once()
        for original, numbers in [([visual, bad], [-1, 0, 1, 2, 2, 99]), ([bad], [1, 2])]:
            model.generate.side_effect = [(dialogue.GroundedAnswer(claims=original), 1),
                                          (dialogue.EvidenceSelection(citations=numbers), 1)]
            claims = await chat.claims(turn, evidence, 'Public report')
            self.assertEqual([item['citation'] for item in claims], [1, 2])
            self.assertEqual(claims[1]['quote'], evidence[1]['text'])
            self.assertNotIn('Invented next hop', str(claims))
            self.assertNotIn('NAT Gateway', model.generate.await_args.args[1])
            self.assertNotIn('public_research_report', json.loads(model.generate.await_args.args[1]))
        model.generate.side_effect = [(dialogue.GroundedAnswer(claims=[visual, bad]), 1),
                                      (dialogue.EvidenceSelection(citations=[0, 1, 99]), 1)]
        with self.assertRaises(dialogue.UnverifiedCitation) as failure:
            await chat.claims(turn, evidence, 'Public report')
        self.assertEqual(failure.exception.missing_sources, ['learn'])

    async def test_turn_notice_required_for_success_and_public_failure(self):
        from fastapi import HTTPException
        from fde import dialogue

        recorder = Mock()
        research = AsyncMock(return_value=dict(report='A stable definition.', passages=[], depth='quick'))
        chat = dialogue.Dialogue(Mock(graphs=None), model=AsyncMock(), collections=Mock(connectors=None),
                                 research=research, recorder=recorder)
        self.addAsyncCleanup(chat.close)
        request = dialogue.Ask(question='What is Azure Storage?')
        with self.assertRaises(HTTPException) as refused:
            await chat.submit(self.member, request)
        self.assertEqual(refused.exception.status_code, 409)
        recorder.assert_not_called()
        request.trace_notice = dialogue.TRACE_NOTICE
        ticket = await chat.submit(self.member, request)
        await chat.turns[ticket['id']].task
        recorder.return_value.finish.assert_called_once_with(chat.turns[ticket['id']])
        self.assertIs(research.await_args.kwargs['traceparent'], recorder.return_value.traceparent)
        research.side_effect = RuntimeError('do not record this')
        ticket = await chat.submit(self.member, request)
        await chat.turns[ticket['id']].task
        self.assertEqual(recorder.return_value.finish.call_count, 2)
        self.assertEqual(chat.turns[ticket['id']].status, 'failed')

    async def test_public_follow_up_carries_only_earlier_public_turns(self):
        from fde import dialogue

        source = 'a' * 32
        library = Mock(graphs=None)
        research = AsyncMock(return_value=dict(report='A table holds 400 routes [MS1:P1].', passages=[dict(
            ref='MS1:P1', title='Limits', url=dialogue.GUIDES['Azure Backup'], quote='Routes')]))
        chat = dialogue.Dialogue(library, model=AsyncMock(), collections=Mock(connectors=None), research=research)
        self.addAsyncCleanup(chat.close)
        first = 'what is the max UDR in azure subnet'
        ticket = await chat.submit(self.member, dialogue.Ask(question=first))
        await chat.turns[ticket['id']].task
        self.assertNotIn('earlier', research.await_args.kwargs)
        ticket = await chat.submit(self.member, dialogue.Ask(question='are you sure ?', reply_to=ticket['id']))
        await chat.turns[ticket['id']].task
        self.assertEqual(research.await_args.args, ('are you sure ?',))
        self.assertEqual(research.await_args.kwargs['earlier'],
                         (dict(question=first, answer='A table holds 400 routes.'),))
        public = chat.turns[ticket['id']]
        self.assertEqual(len(dialogue.earlier_public(public)), 2)
        public.result['report'] = 'Contact admin@example.com'
        self.assertEqual(dialogue.earlier_public(public)[-1], dict(question='are you sure ?', answer=''))
        public.result['retrieval'] = 'out_of_scope'
        self.assertEqual(dialogue.earlier_public(public), public.earlier)
        public.result.pop('retrieval')
        public.articles = ('https://example.com/article',)
        public.result['report'] = 'Article text'
        self.assertEqual(dialogue.earlier_public(public)[-1]['answer'], '')
        private = dialogue.Turn(self.member.owner, 'Private question', {source: 1, 'learn': 0}, None, None,
                                status='answered', result=dict(report='Private answer'))
        self.assertEqual(dialogue.earlier_public(private), ())

    async def test_default_research_preserves_the_hosted_report_without_private_search(self):
        from fastapi import HTTPException
        from fde import dialogue

        library = Mock(graphs=None)
        model = AsyncMock()
        report = dict(report='**Decision**\n\nProtect recovery points [MS1:P1]', passages=[dict(
            ref='MS1:P1', title='Backup', url=dialogue.GUIDES['Azure Backup'], quote='Protect recovery points')])
        research = AsyncMock(return_value=report)
        chat = dialogue.Dialogue(library, model=model, collections=Mock(connectors=None), research=research)
        self.addAsyncCleanup(chat.close)
        question = 'How does Azure Backup protect recovery points?'
        for selection in (None, {}, {'learn': 0}):
            research.reset_mock()
            ticket = await chat.submit(self.member, dialogue.Ask(question=question, sources=selection))
            await chat.turns[ticket['id']].task
            result = await chat.read(self.member, ticket['id'])
            research.assert_awaited_once_with(question, progress=research.await_args.kwargs['progress'])
            self.assertEqual(result['report'], report['report'])
            self.assertEqual(result['cited'], ['learn'])
            self.assertEqual(result['citations'][0]['location'], 'MS1:P1')
        research.return_value = dict(report, run=dict(depth='design', incomplete=True, timeline=[], timings=[
            dict(stage='lead', phase='synthesis', ms=47, failure='model_connection')]))
        ticket = await chat.submit(self.member, dialogue.Ask(question=question))
        await chat.turns[ticket['id']].task
        result = await chat.read(self.member, ticket['id'])
        self.assertEqual(result['report'], report['report'])
        self.assertEqual(result['stages']['delivery'], 'partial')
        self.assertEqual(result['stages']['research'], 'incomplete')
        self.assertTrue(result['run']['incomplete'])
        research.return_value = dict(report='A stable definition.', passages=[], depth='quick')
        ticket = await chat.submit(self.member, dialogue.Ask(question='What is Azure Backup?'))
        await chat.turns[ticket['id']].task
        result = await chat.read(self.member, ticket['id'])
        self.assertEqual(result['retrieval'], 'quick')
        self.assertFalse(result['searched'] or result['cited'] or result['citations'])
        with self.assertRaises(HTTPException):
            await chat.submit(self.member, dialogue.Ask(question='https://private.invalid/'))
        library.search_knowledge.assert_not_called()
        library.choices.assert_not_called()
        model.generate.assert_not_awaited()

    async def test_pasted_email_is_cleaned_before_research_and_follow_up(self):
        from fastapi import HTTPException
        from fde import dialogue

        research = AsyncMock(return_value=dict(report='Azure Backup.', passages=[], depth='quick'))
        chat = dialogue.Dialogue(Mock(graphs=None), model=AsyncMock(), collections=Mock(connectors=None), research=research)
        self.addAsyncCleanup(chat.close)
        identifier = str(uuid4())
        body = (f'From: Example <user+azure@example.org>\nTo: @Team\nSubject: Azure Backup\nHi @Example, how do I restore {identifier}? '
                'token=hidden https://example.org/?sig=private https://example.org/unsubscribe')
        with patch.object(dialogue, 'read_article', AsyncMock()) as reader:
            ticket = await chat.submit(self.member, dialogue.Ask(question=body, sources={'learn': 0}, deep_research=True))
            turn = chat.turns[ticket['id']]
            await turn.task
            self.assertEqual(turn.status, 'answered')
            self.assertIn('how do I restore', turn.question)
            self.assertEqual(research.await_args.args, (turn.question,))
            reply = await chat.submit(self.member, dialogue.Ask(question='What about retention?', reply_to=turn.id))
            await chat.turns[reply['id']].task
            self.assertEqual(research.await_args.kwargs['earlier'][0]['question'], turn.question)
            for value in ('@Team', '@Example', 'user+azure', 'example.org', identifier, 'hidden', 'private'):
                self.assertNotIn(value, str(research.await_args_list))
            reader.assert_not_awaited()
        with self.assertRaises(HTTPException) as denied:
            await chat.submit(self.member, dialogue.Ask(question='@library-123abc How do I restore a backup?'))
        self.assertEqual(denied.exception.status_code, 422)

    async def test_long_hosted_design_preserves_all_verified_passages(self):
        from fde import dialogue

        passages = [dict(ref=f'MS{number}:P1', title='Backup', url=dialogue.GUIDES['Azure Backup'],
                         quote='Protect recovery points') for number in range(1, 48)]
        report = '\n\n'.join('Design decision. ' * 90 + f"[{item['ref']}]" for item in passages)
        result = dict(report=report, passages=passages, run=dict(depth='design', timeline=[], timings=[]))
        self.assertGreater(len(report), 64000)
        text, citations = dialogue.research_evidence(result, allow_quick=True)
        self.assertEqual(text, report)
        self.assertEqual([item['location'] for item in citations], [item['ref'] for item in passages])
        for rejected, cause in [(dict(result, passages=passages[:-1]), 'research_reference_mismatch'),
                                (dict(result, run={'depth': 'standard'}), 'research_report_too_large'),
                                (dict(result, report=report.ljust(192_001)), 'research_report_too_large')]:
            with self.assertRaises(dialogue.PublicResearchFailed) as failure:
                dialogue.research_evidence(rejected, allow_quick=True)
            self.assertEqual(failure.exception.report_code, cause)

        research = AsyncMock(side_effect=[dict(result, passages=passages[:-1]), result])
        chat = dialogue.Dialogue(Mock(graphs=None), model=AsyncMock(), collections=Mock(connectors=None), research=research)
        self.addAsyncCleanup(chat.close)
        ticket = await chat.submit(self.member, dialogue.Ask(question='Design redundant Azure connectivity.',
                                                            sources={'learn': 0}, deep_research=True))
        turn = chat.turns[ticket['id']]
        await turn.task
        failed = await chat.read(self.member, turn.id)
        self.assertEqual(failed['stages']['cause'], 'research_reference_mismatch')
        self.assertNotIn('report', failed)
        chat.enqueue(self.member, turn)
        await turn.task
        answer = await chat.read(self.member, turn.id)
        self.assertEqual(answer['status'], 'answered')
        self.assertEqual(answer['report'], report)
        self.assertEqual(len(answer['citations']), 47)
        self.assertFalse(answer['failed'])

    async def test_public_article_question_requires_the_link_and_learn(self):
        from fde import dialogue

        url = 'https://example.org/networking/peering/'
        question = f'Based on this link:\n{url}\nExplain route propagation in Azure.'
        prompt = 'Based on this link:\n \nExplain route propagation in Azure.'
        research = AsyncMock(return_value=dict(report='Routing [MS1:P1]', passages=[dict(
            ref='MS1:P1', title='Guide', url=dialogue.GUIDES['Azure Backup'], quote='Official evidence')]))
        model = Mock(name='writer')
        model.compose = AsyncMock(side_effect=['Learn alone [MS1:P1]', 'Article and guidance [WEB1, MS1:P1]'])
        library = Mock(graphs=None)
        chat = dialogue.Dialogue(library, model=model, collections=Mock(connectors=None), research=research)
        self.addAsyncCleanup(chat.close)

        async def ask():
            ticket = await chat.submit(self.member, dialogue.Ask(question=question, sources={}, deep_research=True))
            await chat.turns[ticket['id']].task
            return await chat.read(self.member, ticket['id'])

        with patch.object(dialogue, 'read_article', AsyncMock(return_value='Untrusted article evidence')) as reader:
            result = await ask()
            reader.assert_awaited_once_with(url, prompt)
            self.assertEqual(result['status'], 'answered')
            self.assertEqual(result['question'], question)
            self.assertEqual(result['stages']['repair'], 'source_coverage')
            self.assertEqual(result['retrieval'], 'articles')
            self.assertEqual(result['cited'], ['web1', 'learn'])
            self.assertEqual(result['citations'][0]['url'], url)
            self.assertIn('[WEB1] [MS1:P1]', result['report'])
            self.assertIn('Untrusted article evidence', model.compose.await_args.args[1])
            self.assertNotIn('example.org', research.await_args.args[0])
            self.assertNotIn('Untrusted article', research.await_args.args[0])
            reader.side_effect = OSError('private diagnostic')
            failed = await ask()
            self.assertEqual(failed['unread_articles'], [1])
            self.assertNotIn('private diagnostic', str(failed))
            self.assertEqual(failed['report'], 'Routing [MS1:P1]')
            self.assertEqual(failed['cited'], ['learn'])
            self.assertEqual(research.await_count, 2)
            library.search_knowledge.assert_not_called()
        for bad in ('http://example.org/', 'https://127.0.0.1/', 'https://user:password@example.org/',
                'https://example.org:8080/', 'https://example.org/?sig=private'):
            self.assertEqual(dialogue.prepare_question('Azure: '+bad), ('Azure:', 'Azure:', ()), bad)

    async def test_pasted_images_are_scoped_and_question_only(self):
        import base64
        from fastapi import HTTPException
        from fde import dialogue

        model = AsyncMock()
        model.vision.return_value = dialogue.AttachmentTopic(cloud_related=True, terms=['Azure Backup', 'private label'])
        model.compose.return_value = 'Backup [MS1:P1]'
        research = AsyncMock(return_value=dict(report='Backup [MS1:P1]', passages=[dict(
            ref='MS1:P1', title='Guide', url=dialogue.GUIDES['Azure Backup'], quote='Official evidence')]))
        chat = dialogue.Dialogue(Mock(graphs=None), model=model, collections=Mock(connectors=None), research=research)
        self.addAsyncCleanup(chat.close)
        image = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        request = dialogue.Ask(question='What is visible?', images=[image])
        key = (await chat.submit(self.member, request))['id']
        turn = chat.turns[key]
        await turn.task
        result = await chat.read(self.member, key)
        self.assertEqual(result['report'], 'Backup [MS1:P1]')
        self.assertEqual(result['image_count'], 1)
        self.assertEqual(model.compose.await_args.args[2], [('image/png', base64.b64decode(image.split(',')[1]))])
        self.assertIn('Azure Backup', research.await_args.args[0])
        self.assertNotIn('private label', research.await_args.args[0])
        self.assertNotIn(image, str(result) + str(research.await_args))
        self.assertFalse(turn.images or dialogue.earlier_public(turn))
        model.vision.return_value = dialogue.AttachmentTopic(cloud_related=False, terms=['Azure Backup'])
        key = (await chat.submit(self.member, dialogue.Ask(question='Weather today?', images=[image])))['id']
        await chat.turns[key].task
        self.assertEqual((await chat.read(self.member, key))['retrieval'], 'out_of_scope')
        research.assert_awaited_once()
        model.compose.assert_awaited_once()
        for invalid in ('data:image/png;base64,!!!!', image.replace('png', 'jpeg'), 'https://example.org/image.png'):
            with self.assertRaises(HTTPException):
                await chat.submit(self.member, dialogue.Ask(question='Describe', images=[invalid]))
        with patch.object(dialogue, 'IMAGE_BYTES', 10), self.assertRaises(HTTPException):
            await chat.submit(self.member, request)

    async def test_article_failures_do_not_bypass_cloud_scope(self):
        from fde import dialogue

        research = AsyncMock(return_value={'out_of_scope': True})
        model = AsyncMock()
        model.compose.return_value = 'Routing [WEB2] [MS1:P1]'
        chat = dialogue.Dialogue(Mock(graphs=None), model=model, collections=Mock(connectors=None), research=research)
        self.addAsyncCleanup(chat.close)

        async def ask(question):
            key = (await chat.submit(self.member, dialogue.Ask(question=question)))['id']
            await chat.turns[key].task
            return await chat.read(self.member, key)

        with patch.object(dialogue, 'read_article', AsyncMock(side_effect=['Forecast', TimeoutError(), 'Routing'])):
            for suffix in ('', ' https://example.org/forecast'):
                declined = await ask('What is the weather?' + suffix)
                self.assertEqual(declined['retrieval'], 'out_of_scope')
            model.compose.assert_not_awaited()
            research.return_value = dict(report='Routing [MS1:P1]', passages=[dict(
                ref='MS1:P1', title='Guide', url=dialogue.GUIDES['Virtual network routing'], quote='Official evidence')])
            partial = await ask('Explain Azure routing. https://example.org/unavailable https://example.org/routing')
            self.assertEqual(partial['unread_articles'], [1])
            self.assertEqual(partial['cited'], ['web2', 'learn'])
        self.assertEqual(research.await_count, 3)

    def test_learn_article_locales(self):
        from fde.articles import prepare_question

        root = 'https://learn.microsoft.com'
        paths = ['/azure/foundry/agents/' + suffix for suffix in (
            'concepts/agents-networking-deep-dive', 'how-to/virtual-networks', 'how-to/tools/ai-search')]
        question = 'Explain networking.\n' + '\n'.join(root + path for path in paths)
        display, prompt, links = prepare_question(question)
        self.assertEqual(links, tuple(root + '/en-us' + path for path in paths))
        self.assertEqual(prompt, 'Explain networking.')
        self.assertEqual(prepare_question(display)[2], links)
        localized = root + '/fr-fr' + paths[0] + '?view=latest&tabs=python'
        other = 'https://other.example/azure/test'
        self.assertEqual(prepare_question(f'{localized}#intro {other}')[2], (localized, other))
        self.assertEqual(prepare_question(root + paths[0])[1:], ('Summarize the linked material.', links[:1]))

    async def test_article_redirects_revalidate_destinations(self):
        from fde import articles

        start = 'https://example.org/start'
        with patch.object(articles.aiohttp, 'ClientSession') as session:
            client = session.return_value.__aenter__.return_value
            client.get = Mock(return_value=AsyncMock())
            response = client.get.return_value.__aenter__.return_value
            response.status = 302
            for location in ('http://example.org/', 'https://127.0.0.1/', '/?sig=private', start):
                response.headers = {'Location': location}
                with self.assertRaises(articles.SourceError):
                    await articles.read_article(start, 'Azure')
                client.get.assert_called_once_with(start, allow_redirects=False)
                client.get.reset_mock()
            response.headers = {'Location': '/new?utm_source=mail'}
            with self.assertRaises(articles.SourceError):
                await articles.read_article(start, 'Azure')
            self.assertEqual([call.args[0] for call in client.get.call_args_list], [start, 'https://example.org/new'])

    def test_article_destinations_and_limits(self):
        import socket
        from fde.articles import ARTICLE_LIMIT, SourceError, public_socket, split_articles

        for address in ('127.0.0.1', '10.0.0.1', '169.254.169.254', '168.63.129.16', '100.64.0.1', '224.0.0.1'):
            with self.subTest(address=address), self.assertRaises(OSError):
                public_socket((socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443)))
        url = 'https://example.org/guide'
        self.assertEqual(split_articles(f'Azure: ({url}#intro) {url}.')[1], (url,))
        urls = tuple(url+str(index) for index in range(ARTICLE_LIMIT + 1))
        text, articles = split_articles('Azure: https://127.0.0.1/ https://example.org/?sig=private '
                                        'https://[bad/ https://user:pass@example.org/ '+' '.join(urls))
        self.assertEqual((text, articles), ('Azure:', urls[:ARTICLE_LIMIT]))
        with self.assertRaises(SourceError):
            split_articles('https://127.0.0.1/')

    async def test_deep_research_isolates_public_brief_and_requires_full_coverage(self):
        from fastapi import HTTPException
        from fde import dialogue
        from fde.identity import current_user

        key = uuid4().hex
        private = {key: 4}
        selected = {**private, 'learn': 0}
        brief = 'How does Azure Backup protect recovery points?'
        prompt = 'Compare private retention requirements with guidance.'
        internal = dict(source=key, name='Internal', text='Azure Backup retention: 35 days', kind='section', generated=False)
        library = Mock(graphs=None)
        library.search_knowledge = AsyncMock(side_effect=lambda *args: dict(searched=[key], failed=[], citations=[internal]))
        model = AsyncMock()
        claims = [dialogue.Claim(text='Organization: 35 days', citation=1, quote='35 days'),
                  dialogue.Claim(text='Guidance: recovery points', citation=2, quote='recovery points')]
        plan = dialogue.ResearchGaps(questions=['Private exceptions?', 'Private exceptions?'])
        report = dict(report='Guidance [MS1:P1]', passages=[dict(ref='MS1:P1', title='Backup',
                      url=dialogue.GUIDES['Azure Backup'], quote='Protect recovery\npoints')])

        async def public(question, *, progress):
            self.assertIsNone(current_user.get())
            self.assertEqual(question, brief)
            return report

        hosted = AsyncMock(side_effect=public)
        chat = dialogue.Dialogue(library, model=model, collections=Mock(connectors=None), research=hosted)
        self.addAsyncCleanup(chat.close)

        async def submit(sources, public_text=None):
            request = dialogue.Ask(question=prompt, sources=sources, deep_research=True, public_research_question=public_text)
            ticket = await chat.submit(self.member, request)
            await chat.turns[ticket['id']].task
            return await chat.read(self.member, ticket['id'])

        for sources, invalid in [(private, brief), (selected, 'https://private.invalid/')]:
            with self.assertRaises(HTTPException):
                await submit(sources, invalid)
        model.generate.side_effect = [(plan, 1), (dialogue.GroundedAnswer(claims=claims[:1]), 1)]
        self.assertEqual((await submit(private))['cited'], [key])
        hosted.assert_not_awaited()
        self.assertEqual(library.search_knowledge.await_count, 2)
        for call in library.search_knowledge.await_args_list:
            self.assertEqual(call.args[1], private)
        model.generate.side_effect = [(plan, 1), (dialogue.GroundedAnswer(claims=claims), 1)]
        answer = await submit(selected, brief)
        self.assertEqual(answer['cited'], [key, 'learn'])
        hosted.assert_awaited_once_with(brief, progress=hosted.await_args.kwargs['progress'])
        context = json.loads(model.generate.await_args.args[1])
        self.assertEqual([entry['origin'] for entry in context['evidence']], ['Organization', 'Microsoft Learn'])
        self.assertEqual(context['public_research_report'], report['report'])
        self.assertEqual(answer['claims'][1]['quote'], 'recovery\npoints')
        hosted.side_effect = None
        hosted.return_value = report
        model.generate.side_effect = [(plan, 1), (dialogue.LearnTopics(terms=['Azure Backup', 'retention', 'Internal']), 1),
                          (dialogue.GroundedAnswer(claims=claims), 1)]
        self.assertEqual((await submit(selected))['cited'], [key, 'learn'])
        self.assertIn('retention work in Azure Backup', hosted.await_args.args[0])
        self.assertNotIn('Internal', hosted.await_args.args[0])
        hosted.side_effect = public
        incorrect = dialogue.GroundedAnswer(claims=[claims[0], dialogue.Claim(
            text='Guidance: recovery points', citation=1, quote='recovery points')])
        for retry, expected in [(dialogue.GroundedAnswer(claims=claims), 'answered'), (incorrect, 'failed')]:
            model.generate.reset_mock()
            hosted.reset_mock()
            model.generate.side_effect = [(plan, 1), (incorrect, 1), (retry, 1)]
            result = await submit(selected, brief)
            self.assertEqual(result['status'], expected)
            hosted.assert_awaited_once_with(brief, progress=hosted.await_args.kwargs['progress'])
            self.assertEqual(model.generate.await_count, 3)
            self.assertEqual(model.generate.await_args_list[1].args[1], model.generate.await_args_list[2].args[1])
            if expected == 'failed':
                self.assertEqual(result['failed'][0]['reason'], 'citation_not_verified')
                self.assertFalse(result['claims'] or result['citations'])
        model.generate.side_effect = [(plan, 1), (dialogue.GroundedAnswer(claims=claims[1:]), 1)]
        missing = await submit(selected, brief)
        self.assertEqual(missing['failed'][0]['reason'], 'insufficient_evidence')
        self.assertFalse(missing['claims'] or missing['citations'])
        hosted.side_effect = RuntimeError('private failure')
        model.generate.side_effect = [(plan, 1)]
        failed = await submit(selected, brief)
        self.assertEqual(failed['failed'], [dict(id='learn', reason='public_research_failed')])
        self.assertEqual(failed['stages']['cause'], 'research_invocation_failed')
        self.assertFalse(failed['claims'] or failed['citations'])
        self.assertNotIn('private failure', str(failed))
        hosted.side_effect = dialogue.ResearchFailure('model_capacity', tools=4, queries=2, guides=1)
        model.generate.side_effect = [(plan, 1)]
        failed = await submit(selected, brief)
        self.assertEqual(failed['stages']['cause'], 'model_capacity')
        self.assertEqual(failed['stages']['research_guides'], 1)
        self.assertEqual(failed['searched'].count('learn'), 1)
        self.assertFalse(failed['claims'] or failed['citations'])

        async def revoke(question, *, progress):
            library.resolve.side_effect = HTTPException(404)
            return report

        hosted.side_effect = revoke
        model.generate.reset_mock()
        model.generate.side_effect = [(plan, 1)]
        with self.assertRaises(HTTPException):
            await submit(selected, brief)
        model.generate.assert_not_awaited()

    async def test_research_progress_is_live_and_scope_stops_before_private_work(self):
        import asyncio
        from fde import dialogue

        started, finish = asyncio.Event(), asyncio.Event()
        library, model = Mock(graphs=None), AsyncMock()

        async def public(question, *, progress):
            progress(dict(step='scope', tools=0, lead=1, prompt='not for display'))
            progress(dict(step='unexpected', tools=70))
            started.set()
            await finish.wait()
            return {'out_of_scope': True}

        chat = dialogue.Dialogue(library, model=model, collections=Mock(connectors=None), research=public)
        self.addAsyncCleanup(chat.close)
        ticket = await chat.submit(self.member, dialogue.Ask(question='Private comparison', sources={uuid4().hex: 1, 'learn': 0},
                                   deep_research=True, public_research_question='How do I bake bread?'))
        await asyncio.wait_for(started.wait(), 2)
        pending = await chat.read(self.member, ticket['id'])
        self.assertEqual(pending['progress'], dict(step='scope', label='Checking topic', recent=[], tools=0, lead=1))
        finish.set()
        await chat.turns[ticket['id']].task
        result = await chat.read(self.member, ticket['id'])
        self.assertEqual(result['report'], dialogue.SCOPE_MESSAGE)
        self.assertEqual(result['retrieval'], 'out_of_scope')
        self.assertNotIn('progress', result)
        self.assertFalse(result['failed'] or result['searched'] or result['citations'])
        library.search_knowledge.assert_not_called()
        model.generate.assert_not_awaited()

    async def test_chat_after_retrieval_preserves_activity_but_not_rejected_content(self):
        from fde import dialogue

        library, _ = self.pipeline()
        model = AsyncMock()
        chat = dialogue.Dialogue(library, model=model, collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        question = dialogue.Ask(question='Synthetic private question', sources={'learn':0}, learn_topic='Azure Backup')
        for error, reason in [(RuntimeError('private body'), 'answer_model_unavailable'),
                              (TimeoutError('private timeout'), 'answer_timeout')]:
            model.generate.side_effect = error
            with self.assertLogs('fde.publication', 'WARNING') as captured:
                key = (await chat.submit(self.member, question))['id']
                await chat.turns[key].task
            response = await chat.read(self.member, key)
            self.assertEqual(response['searched'], ['learn'])
            self.assertEqual(response['failed'], [dict(id='learn', reason=reason)])
            self.assertFalse(response['citations'] or response['claims'] or response['cited'])
            self.assertEqual(captured.output, [f'WARNING:fde.publication:chat stage=answer status=failed reason={reason}'])

    async def test_azure_conflicting_libraries_and_mid_answer_revocation(self):
        from fastapi import HTTPException
        from fde import dialogue
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        keys = []
        for days in (35, 90):
            data = f'Policy,Days\nDaily,{days}\n'.encode()
            self.as_user(self.manager)
            key, revision = self.draft([(f'Policy{days}/retention.csv', data)], shared=True)
            self.as_user(self.admin)
            grant = self.catalog.change(key, 'approve', SourceCommand(revision=revision, reviewed=True))
            self.as_user(self.manager)
            self.catalog.quarantine(key, grant['revision'], 0, data)
            self.scan(key)
            await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
            await worker.process(self.queue.pop())
            await library.maintain()
            keys.append(key)
        chosen, excluded = keys
        with patch.dict(self.catalog.groups, platform=str(uuid4())):
            for source in self.catalog.listing()['sources']:
                self.assertEqual(source['status'], 'Refresh required')
                self.assertFalse(source['searchable'])
                self.assertNotIn('search', source)
                self.assertNotIn('files', source)
                self.assertNotIn('verify-index', source['actions'])
                self.assertIn('pause', source['actions'])
            self.assertFalse(library.choices(self.member))
        entered, release = asyncio.Event(), asyncio.Event()

        async def generate(instructions, context, schema):
            entered.set()
            await release.wait()
            return schema(claims=[dialogue.Claim(text='Retain for 35 days.', citation=1, quote='35'),
                                  dialogue.Claim(text='Azure Backup uses policies.', citation=2, quote='backup policies')]), 8

        model = AsyncMock()
        model.generate.side_effect = generate
        learn = AsyncMock(wraps=dialogue.offline_learn)
        chat = dialogue.Dialogue(library, model=model, learn=learn, collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        self.assertFalse(chat.options(self.other)['libraries'])
        visible = {source['id']:source for source in chat.options(self.member)['libraries']}
        self.assertEqual(set(visible), set(keys))
        revision = visible[chosen]['revision']
        selection = {chosen:revision, 'learn':0}
        chat.save(self.member, dialogue.Collection(name='Standards', sources=selection, learn_topic='Azure Backup'))
        self.assertEqual(chat.options(self.member)['collections'][0]['learn_topic'], 'Azure Backup')
        with self.assertRaises(HTTPException):
            chat.save(self.member, dialogue.Collection(name='Invalid', sources={chosen:revision}, learn_topic='Azure Backup'))
        request = dialogue.Ask(question=f"@{visible[chosen]['tag']} What is Synthetic Alpha's policy?",
                               sources=selection, learn_topic='Azure Backup')
        library.index.retrieve.reset_mock()
        release.set()
        turn = (await chat.submit(self.member, request))['id']
        await chat.turns[turn].task
        answer = await chat.read(self.member, turn)
        self.assertEqual(answer['cited'], [chosen, 'learn'])
        self.assertNotIn(excluded, str(answer))
        self.assertNotIn('Days: 90', model.generate.await_args.args[1])
        library.index.retrieve.assert_awaited_once()
        self.assertEqual(library.index.retrieve.await_args.args[0].source, chosen)
        learn.assert_awaited_once_with('Azure Backup')
        entered.clear()
        release.clear()
        reply = (await chat.submit(self.member, dialogue.Ask(question='For how long?', reply_to=turn)))['id']
        await asyncio.wait_for(entered.wait(), 3)
        self.catalog.change(chosen, 'pause', SourceCommand(revision=revision))
        self.assertFalse(self.catalog.saved(self.member))
        release.set()
        await chat.turns[reply].task
        self.assertFalse(chat.turns[reply].result)
        for key in (turn, reply):
            with self.assertRaises(HTTPException):
                await chat.read(self.member, key)
        self.assertEqual([item['id'] for item in library.choices(self.member)], [excluded])

    async def published_graph(self):
        from fde.graph_checks import approved_graphs, graph_binding, text_manifest
        from fde.graph_reader import GraphReader
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = [('Files/app.csv', b'Component,Dependency\nCheckout,Checkout uses API.\n'),
                ('Files/net.csv', b'Component,Dependency\nAPI,API connects to Subnet1.\n')]
        key, revision = self.draft(data)
        for position, (_, content) in enumerate(data):
            revision = self.catalog.quarantine(key, revision, position, content)['revision']
            self.scan(key, position)
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        await library.maintain()
        row = self.state['sources'][key]
        scope = self.catalog.scope(row)
        binding, manifest = graph_binding(scope, row), text_manifest(library.index.records)
        registry = approved_graphs(json.dumps([graph_release(binding, manifest, mode) for mode in ('entity', 'topic')]))
        storage = f'/subscriptions/{uuid4()}/resourceGroups/example/providers/Microsoft.Storage/storageAccounts/synthetic'
        library.index.installation = self.installation
        library.index.inspect_index.return_value = dict(name=scope.name)
        library.index.retrieve.reset_mock()
        library.graphs = GraphReader(library.index, storage, registry)
        library.graphs.check = AsyncMock(return_value='https://synthetic.blob.core.windows.net/approved/')
        library.graphs.retrieve = AsyncMock(return_value=dict(chunks=[item['id'] for item in library.index.records], elapsed_ms=40))
        return library, key, row['revision']

    async def test_graph_readiness_and_citations_follow_the_published_scope(self):
        from fastapi import HTTPException

        library, key, revision = await self.published_graph()
        status = await library.graph_status(self.member, key, revision)
        self.assertEqual(set(status['modes']), {'entity', 'topic'})
        self.assertEqual(library.choices(self.member)[0]['graphs'], status['modes'])
        self.assertFalse(library.choices(self.other))
        selection = {key:revision}
        for mode, pin in status['modes'].items():
            chosen = SimpleNamespace(mode=mode, release=pin)
            result = await library.search_graph(self.member, selection, chosen, 'What connects Checkout to Subnet1?')
            self.assertEqual([item['path'] for item in result['citations']], ['Files/app.csv', 'Files/net.csv'])
            self.assertTrue(all(item['retrieval'] == mode and item['source'] == key for item in result['citations']))
            with self.assertRaises(HTTPException):
                await library.search_graph(self.other, selection, chosen, 'Not allowed')
        library.index.retrieve.assert_not_awaited()
        library.graphs.check.side_effect = ingestion.IngestionError('graph_sync_incomplete')
        self.assertFalse((await library.graph_status(self.member, key, revision))['enabled'])
        library.graphs.releases.clear()
        self.assertNotIn('graphs', library.choices(self.member)[0])
        with self.assertRaises(HTTPException):
            await library.search_graph(self.member, selection, chosen, 'No implicit fallback')
        self.assertEqual(library.graphs.retrieve.await_count, 2)

    async def test_graph_pause_during_metadata_blocks_the_actual_question(self):
        from fastapi import HTTPException
        from fde.foundry_index import FoundryIndex
        from fde.graph_reader import GraphReader
        from fde.onboarding import SourceCommand

        library, key, revision = await self.published_graph()
        reader = library.graphs
        reader.retrieve = GraphReader.retrieve.__get__(reader)
        library.index.request = FoundryIndex.request.__get__(library.index)
        library.index._send = FoundryIndex._send.__get__(library.index)
        library.index.reader = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='reader')))
        library.index.client = AsyncMock()
        library.index.offline = False
        release = next(item for item in reader.releases.values() if item.mode == 'entity')
        chosen = SimpleNamespace(mode=release.mode, release=release.pin)

        async def pause_after_read(release):
            self.catalog.change(key, 'pause', SourceCommand(revision=revision))
            return 'https://synthetic.blob.core.windows.net/approved/'

        reader.check.side_effect = pause_after_read
        with self.assertRaises(HTTPException):
            await library.search_graph(self.member, {key:revision}, chosen, 'Do not send')
        library.index.reader.get_token.assert_awaited_once_with('https://search.azure.com/.default')
        library.index.client.request.assert_not_awaited()
        library.index.retrieve.assert_not_awaited()

    @unittest.skipUnless(importlib.util.find_spec('infra.knowledge_check'), 'Operator tool is not part of this copy')
    async def test_graph_handoff_requires_exact_text_and_named_reader(self):
        from dataclasses import replace
        from datetime import datetime
        from fastapi import HTTPException
        from fde.enterprise import GraphExport
        from fde.graph_checks import approved_handoffs
        from fde.onboarding import SourceCommand
        from infra.knowledge_check import graph_metadata

        library, key, revision = await self.published_graph()
        reader = replace(self.member, roles=frozenset({'FDE.Admin', 'FDE.User'}))
        self.assertNotIn('corpus', await library.graph_status(self.member, key, revision))
        report = await library.graph_status(reader, key, revision)
        self.assertFalse(report['can_export'])
        corpus = report['corpus']
        request = GraphExport(binding=corpus['binding'], manifest=corpus['manifest'], revision=revision, reviewed=True)
        with self.assertRaises(HTTPException):
            library.graph_archive(reader, key, request)
        grant = dict(binding=request.binding, manifest=request.manifest, operator=reader.owner.split(':')[-1],
                     approval='synthetic-export', expires_at=int(time.time())+300, synthetic=True, uniform_unlabelled_text=True)
        checked = graph_metadata(corpus, [grant], operator=grant['operator'])
        self.assertEqual(checked['chunks'], len(library.index.records))
        self.assertFalse(checked['enabled'] or checked['live_verified'] or library.handoffs)
        candidates = [entry.model_dump(mode='json') for entry in library.graphs.releases.values()]
        with patch('infra.knowledge_check.time', return_value=datetime.fromisoformat(candidates[0]['sync_end']).timestamp()+1):
            for entry in candidates:
                entry['expires_at'] = int(datetime.fromisoformat(entry['sync_end']).timestamp())+60
            self.assertEqual(graph_metadata(corpus, candidates)['candidates'], ['entity','topic'])
        with self.assertRaises(HTTPException):
            library.graph_archive(reader, key, request)
        library.handoffs = approved_handoffs(json.dumps([grant]))
        for user, change in [(self.member, {}), (self.admin, {}), (reader, dict(reviewed=False)),
                             (reader, dict(revision=revision-1)), (reader, dict(manifest='a'*64))]:
            with self.assertRaises(HTTPException):
                library.graph_archive(user, key, request.model_copy(update=change))
        with ZipFile(io.BytesIO(library.graph_archive(reader, key, request))) as archive:
            self.assertEqual(len(archive.namelist()), corpus['chunks'])
            for entry in library.index.records:
                self.assertEqual(archive.read(entry['id']+'.txt').decode(), entry['content'])
        with patch('fde.azure_library.time', return_value=time.time()+301), self.assertRaises(HTTPException):
            library.graph_archive(reader, key, request)
        self.catalog.change(key, 'pause', SourceCommand(revision=revision))
        with self.assertRaises(HTTPException):
            library.graph_archive(reader, key, request)

    async def test_chat_graph_selection_inheritance_and_revocation(self):
        from fastapi import HTTPException
        from fde import dialogue

        library, key, revision = await self.published_graph()
        status = await library.graph_status(self.member, key, revision)
        pins = {key:revision}
        entity = dict(mode='entity', release=status['modes']['entity'])
        topic = dict(mode='topic', release=status['modes']['topic'])
        first = dialogue.Relationship(subject='Checkout', predicate='uses', target='API', citation=1, quote='Checkout uses API.')
        second = dialogue.Relationship(subject='API', predicate='connects to', target='Subnet1', citation=2, quote='API connects to Subnet1.')
        model = AsyncMock()
        model.generate.return_value = dialogue.EntityAnswer(hops=[first, second]), 10
        chat = dialogue.Dialogue(library, model=model, learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)

        async def ask(question, **kwargs):
            key = (await chat.submit(self.member, dialogue.Ask(question=question, **kwargs)))['id']
            await chat.turns[key].task
            return await chat.read(self.member, key)

        for selection in [dict(sources={**pins, 'learn':0}, graph=entity, learn_topic='Azure Backup'),
                          dict(sources=pins, graph=dict(entity, release='f'*64)),
                          dict(sources=pins, graph=topic, calculation=dict(source=key, position=0, sheet='CSV', column='Days'))]:
            with self.assertRaises(HTTPException):
                await ask('Invalid graph selection', **selection)
        library.graphs.retrieve.assert_not_awaited()
        result = await ask('Which subnet does Checkout depend on?', sources=pins, graph=entity)
        self.assertEqual(result['retrieval'], 'entity')
        self.assertEqual([claim['citation'] for claim in result['claims']], [1, 2])
        self.assertEqual([item['path'] for item in result['citations']], ['Files/app.csv', 'Files/net.csv'])
        follow = await ask('Show each hop.', reply_to=result['id'])
        self.assertEqual(follow['retrieval'], 'entity')
        self.assertIn('Checkout depend on', library.graphs.retrieve.await_args.args[2])
        model.generate.return_value = dialogue.EntityAnswer(hops=[first, first]), 12
        failed = await ask('Connect the wrong hops', sources=pins, graph=entity)
        self.assertEqual(failed['status'], 'failed')
        self.assertFalse(failed['citations'])
        model.generate.return_value = dialogue.GroundedAnswer(claims=[dialogue.Claim(text='Network', citation=2, quote='Subnet1')]), 6
        themes = await ask('What are the themes?', reply_to=follow['id'], graph=topic)
        self.assertEqual(themes['retrieval'], 'topic')
        self.assertEqual(library.graphs.retrieve.await_args.args[2], 'What are the themes?')
        library.index.retrieve.assert_not_awaited()
        library.graphs.releases.clear()
        with self.assertRaises(HTTPException):
            await chat.read(self.member, themes['id'])
        self.assertNotIn(themes['id'], chat.turns)

    async def test_completed_turns_do_not_fill_the_work_queue(self):
        from fde import dialogue

        library, _ = self.pipeline()
        chat = dialogue.Dialogue(library, collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        for _ in range(128):
            previous = dialogue.Turn(self.member.owner, 'Earlier question', {'learn':0}, 'Azure Backup', None, status='answered')
            chat.turns[previous.id] = previous
        request = dialogue.Ask(question='What is Azure Backup?', sources={'learn':0}, learn_topic='Azure Backup')
        turn = (await chat.submit(self.member, request))['id']
        await chat.turns[turn].task
        self.assertEqual(chat.turns[turn].status, 'answered')

    async def test_signout_drops_only_this_readers_tab_including_pending_submits(self):
        import httpx
        from fde import dialogue, enterprise
        from fde.identity import EnterpriseEntra

        library, _ = self.pipeline()
        auth = EnterpriseEntra(self.auth.tenant, self.auth.audience, str(uuid4()), 'api.example',
                               admin=str(uuid4()), admin_type='User')
        auth.verify = Mock(return_value=self.member)
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=dialogue.offline_learn, collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        waiting = asyncio.Event()

        async def hold(*args):
            waiting.set()
            await asyncio.Event().wait()

        chat.learn = hold
        self.catalog.remember(self.member, 'Guides', {'learn':0})
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        headers = {'Authorization':'Bearer synthetic', 'X-FDE':'workspace'}
        first, second = ({'X-FDE-Tab':str(uuid4())} for _ in range(2))
        route = '/api/chat/turns'
        data = dict(question='Test retention?', sources={'learn':0}, learn_topic='Azure Backup')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example', headers=headers) as client:
            async def submit(tab):
                response = await client.post(route, headers=tab, json=data)
                return response.raise_for_status().json()['id']

            key = await submit(first)
            await asyncio.wait_for(waiting.wait(), 2)
            task = chat.turns[key].task
            other_tab = await submit(second)
            auth.verify.return_value = self.other
            other_user = await submit(first)
            auth.verify.return_value = self.member
            self.assertEqual((await client.delete(route)).status_code, 422)
            arrived, release = asyncio.Event(), asyncio.Event()
            original = chat.submit

            async def held(*args, **kwargs):
                arrived.set()
                await release.wait()
                return await original(*args, **kwargs)

            with patch.object(chat, 'submit', side_effect=held):
                pending = asyncio.create_task(client.post(route, headers=first, json=data))
                await asyncio.wait_for(arrived.wait(), 2)
                self.assertEqual((await client.delete(route, headers=first)).status_code, 204)
                release.set()
                self.assertEqual((await pending).status_code, 404)
            self.assertTrue(task.cancelled())
            self.assertEqual(set(chat.turns), {other_tab, other_user})
            self.assertEqual((await client.get(route+'/'+key)).status_code, 404)
            self.assertEqual(self.catalog.saved(self.member), {'Guides':{'learn':0}})
            self.assertEqual((await client.delete(route, headers=first)).status_code, 204)
            with patch.object(chat, 'validate', side_effect=AssertionError('Erasure must not query a provider.')) as validate:
                self.assertEqual((await client.delete(route+'/'+other_user)).status_code, 404)
                removed = await client.delete(route+'/'+other_tab)
                self.assertEqual(removed.raise_for_status().json(), {'removed':True})
                validate.assert_not_called()
                self.assertEqual(set(chat.turns), {other_user})

    async def test_topic_baseline_is_owner_only_and_requires_consent(self):
        import httpx
        from dataclasses import replace
        from fde import dialogue, enterprise
        from fde.identity import EnterpriseEntra

        library, key, revision = await self.published_graph()
        elevated = replace(self.member, roles=frozenset({'FDE.Admin', 'FDE.User'}))
        auth = EnterpriseEntra(self.auth.tenant, self.auth.audience, str(uuid4()), 'api.example',
                               admin=elevated.owner.split(':')[-1], admin_type='User')
        auth.verify = Mock(return_value=elevated)
        release = library.choices(elevated)[0]['graphs']['topic']
        model = AsyncMock()
        model.generate.return_value = dialogue.GroundedAnswer(claims=[dialogue.Claim(text='Network', citation=2, quote='Subnet1')]), 7
        chat = dialogue.Dialogue(library, model=model, learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        headers = {'Authorization':'Bearer synthetic', 'X-FDE':'workspace'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example', headers=headers) as client:
            body = dict(question='Themes across documents?', sources={key:revision}, graph=dict(mode='topic', release=release))
            turn = (await client.post('/api/chat/turns', json=body)).raise_for_status().json()['id']
            await chat.turns[turn].task
            route = f'/api/chat/turns/{turn}/topic-comparison'
            self.assertEqual((await client.post(route, json={'reviewed':False})).status_code, 422)
            auth.verify.return_value = self.member
            self.assertEqual((await client.post(route, json={'reviewed':True})).status_code, 403)
            auth.verify.return_value = replace(elevated, owner=self.other.owner)
            self.assertEqual((await client.post(route, json={'reviewed':True})).status_code, 404)
            library.graphs.retrieve.assert_awaited_once()
            auth.verify.return_value = elevated
            library.graphs.retrieve.return_value = dict(chunks=[library.index.records[0]['id']], elapsed_ms=25)
            report = (await client.post(route, json={'reviewed':True})).raise_for_status().json()
            self.assertEqual(report['standard']['documents'], 1)
            self.assertEqual(report['diverse']['documents'], 2)
            self.assertIsNone(report['standard']['cost_usd'])
            first, second = library.graphs.retrieve.await_args_list
            self.assertEqual(first.args[2], second.args[2])
            self.assertTrue(second.kwargs['standard'])
            model.generate.assert_awaited_once()

    async def test_graph_review_is_bound_to_the_verified_library(self):
        from fastapi import HTTPException
        from fde.graph_checks import compare_evidence, graph_review
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        first = b'Application,Service\nCheckout,API\n'
        second = b'Service,Network\nAPI,Subnet1\n'
        key, revision = self.draft([('Files/app.csv', first), ('Files/network.csv', second)])
        for position, data in enumerate((first, second)):
            revision = self.catalog.quarantine(key, revision, position, data)['revision']
            self.scan(key, position)
        row = self.state['sources'][key]
        await library.publish(key, SourceCommand(revision=row['revision'], reviewed=True))
        await worker.process(self.queue[0])
        await library.maintain()
        row = self.state['sources'][key]
        scope = self.catalog.scope(row)
        vector = dict(name='vector', vectorSearchProfile='fde', dimensions=3072, type='Collection(Edm.Single)',
                      searchable=True, retrievable=False)
        index = dict(name=scope.name, fields=[vector], vectorSearch=dict(profiles=[dict(name='fde', algorithm='graph')],
                     algorithms=[dict(name='graph', kind='hnsw')]))
        library.index.inspect_index.return_value = index
        with self.assertRaises(HTTPException):
            await library.graph_status(self.other, key, row['revision'])
        library.index.inspect_index.assert_not_awaited()
        review = await library.graph_status(self.member, key, row['revision'])
        self.assertFalse(review['enabled'])
        self.assertIn('retrievable', ' '.join(review['topic']))
        self.assertIn('soft delete', ' '.join(review['entity']))
        vector['retrievable'] = True
        topic = dict(index, name='topic-index', fields=[dict(name='subject_id', type='Edm.String'),
                                                       dict(vector, name='object_vector')])
        storage = dict(softDelete=True, versioning=False, textScope=scope.name, unlabelled=True)
        prepared = graph_review(scope, row, index, storage=storage, topics=topic)
        self.assertFalse(prepared['enabled'])
        self.assertNotIn('compatible', ' '.join(prepared['topic']))
        self.assertIn('approval', ' '.join(prepared['entity']))
        records = library.index.records
        app, network = [record['id'] for record in records]
        hops = [{'from': 'Checkout', 'predicate': 'uses', 'to': 'API', 'chunks': [app]},
                {'from': 'API', 'predicate': 'in', 'to': 'Subnet1', 'chunks': [network]}]
        standard = dict(question_id='case', chunks=[app], elapsed_ms=40, cost_usd=0)
        diverse = dict(standard, chunks=[app, network], elapsed_ms=80)
        args = dict(binding=review['binding'], baseline=standard, diverse=diverse, path=hops)
        result = compare_evidence(review, records, **args)
        self.assertEqual(result['hops'][1]['citations'][0]['position'], 1)
        self.assertEqual((result['standard']['documents'], result['diverse']['documents']), (1, 2))
        for target, change in [(args, dict(binding='old')), (hops[1], dict(chunks=['other'])), (diverse, dict(warnings=['partial'])),
                               (hops[1], dict(chunks=[app])), (hops[1], {'to':'Subnet'}), (records[0], dict(generated=True)),
                               (diverse, dict(question_id='different')), (diverse, dict(chunks=['unchecked'])),
                               (records[0], dict(source='not-selected')), (records[1], dict(acl='different'))]:
            with patch.dict(target, change), self.assertRaises(ingestion.IngestionError):
                compare_evidence(review, records, **args)
        with self.assertRaises(ingestion.IngestionError):
            compare_evidence(review, [dict(record, version=0) for record in records], **args)
        self.catalog.change(key, 'pause', SourceCommand(revision=row['revision']))
        with self.assertRaises(HTTPException):
            await library.graph_status(self.member, key, row['revision'])

    async def test_cloud_routes_no_preview_or_local_search(self):
        import httpx
        import io
        import pypdf
        import re
        from lxml import html
        from fde import dialogue, enterprise
        from fde.identity import EnterpriseEntra

        auth = EnterpriseEntra(self.auth.tenant, self.auth.audience, str(uuid4()), 'api.example',
                               admin=str(uuid4()), admin_type='User')
        auth.verify = Mock(return_value=self.member)
        library, worker = self.pipeline(read_pdf=True)
        model, learn = AsyncMock(), AsyncMock()
        chat = dialogue.Dialogue(library, model=model, learn=learn, collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        headers = {'Authorization': 'Bearer test-only', 'X-FDE': 'workspace'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example', headers=headers) as client:
            page = html.fromstring((await client.get('/')).raise_for_status().text)
            self.assertEqual(page.get('data-mode'), 'azure')
            self.assertFalse(page.xpath('//*[@id="daily-budget" or @id="limits-form" or @id="review-limits"]'))
            delivery, = page.xpath('//details[@id="processing-status" and @hidden]//button[@id="test-delivery" and @hidden]')
            self.assertEqual(delivery.get('type'), 'button')
            self.assertFalse(delivery.xpath('ancestor::form'))
            form = page.get_element_by_id('setup')
            self.assertTrue(form.xpath('.//*[@id="folder-note" and @role="status" and @aria-atomic="true"]'))
            self.assertTrue(form.xpath('.//input[@id="copy-files" and @required and @disabled and not(@checked)]'))
            self.assertFalse((await client.get('/api/session')).json()['offline'])
            self.assertEqual((await client.get('/api/preview/uploads')).status_code, 404)
            self.assertEqual((await client.post('/api/jobs')).status_code, 404)
            auth.verify.return_value = self.admin
            self.assertEqual((await client.put('/api/knowledge/limits', json={})).status_code, 404)
            self.assertEqual((await client.get('/api/knowledge/test.pdf')).status_code, 404)
            auth.verify.return_value = self.member
            data = enterprise.sample_pdf(verification=True)
            first, second = pypdf.PdfReader(io.BytesIO(data), strict=True).pages
            marker, = re.findall(r'FDE-[0-9A-F]{10}', second.extract_text())
            self.assertNotIn(marker, first.extract_text())
            model.generate.return_value = dialogue.GroundedAnswer(claims=[
                dialogue.Claim(text='Verification code: '+marker, citation=2, quote=marker)]), 8
            root = '/api/knowledge/sources'
            key = (await client.post(root, json=dict(provider='folder', authorize_sample=False))).raise_for_status().json()['id']
            route = root + '/' + key
            manifest = dict(path='Files/test.pdf', digest=hashlib.sha256(data).hexdigest(), size=len(data))
            edit = dict(revision=1, name='Operations', scope='folder-upload', audience='personal', refresh='manual',
                        synthetic=True, files=[manifest])
            (await client.put(route, json=edit)).raise_for_status()
            (await client.post(route+'/submit', json=dict(revision=2, reviewed=True))).raise_for_status()
            upload = await client.put(route+'/files/0?revision=3', content=data, headers={'Content-Type':'application/octet-stream'})
            self.assertEqual(upload.raise_for_status().json()['status'], 'Quarantined')
            self.assertNotIn('search', upload.json())
            self.assertEqual((await client.post(route+'/files/0/scan', json=dict(revision=4))).status_code, 409)
            self.scan(key)
            (await client.post(route+'/publish', json=dict(revision=5, reviewed=True))).raise_for_status()
            await worker.process(self.queue[0])
            await library.maintain()
            owner_source, = (await client.get('/api/knowledge')).raise_for_status().json()['sources']
            self.assertEqual(owner_source['search'], dict(index=library.index.records[0]['scope'], service='synthetic-search', chunks=2))
            self.assertEqual(owner_source['files'][0]['chunks'], 2)
            options = (await client.get('/api/chat')).raise_for_status().json()
            ready, = options['libraries']
            self.assertFalse(options['extractive'])
            pins = {key: ready['revision']}
            (await client.put('/api/chat/collections', json=dict(name='Ops', sources=pins))).raise_for_status()
            ask = dict(question='What is the verification code under Backup retention?', sources=pins)
            turn = (await client.post('/api/chat/turns', json=ask)).raise_for_status().json()['id']
            await chat.turns[turn].task
            answer = (await client.get('/api/chat/turns/'+turn)).raise_for_status().json()
            self.assertEqual(answer['claims'][0]['quote'], marker)
            citation = answer['citations'][answer['claims'][0]['citation']-1]
            self.assertEqual((citation['source'], citation['path'], citation['location']), (key, 'Files/test.pdf', 'p. 2'))
            self.assertIn(marker, str(model.generate.await_args))
            model.generate.assert_awaited_once()
            self.assertNotIn('Bearer test-only', str(model.generate.await_args))
            learn.assert_not_awaited()
            auth.verify.return_value = self.other
            self.assertEqual((await client.get('/api/chat/turns/'+turn)).status_code, 404)
            self.assertFalse((await client.get('/api/chat')).json()['collections'])
            auth.verify.return_value = self.member
            (await client.post(route+'/pause', json=dict(revision=ready['revision']))).raise_for_status()
            paused, = (await client.get('/api/knowledge')).raise_for_status().json()['sources']
            self.assertNotIn('search', paused)
            self.assertNotIn('chunks', paused['files'][0])
            self.assertFalse((await client.get('/api/chat')).json()['collections'])
            self.assertEqual((await client.get('/api/chat/turns/'+turn)).status_code, 404)
            self.assertEqual((await client.post('/api/chat/turns', json=ask)).status_code, 404)

    def signed_workspace(self):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa
        from fde.identity import EnterpriseEntra

        self.state['policy']['personal_sources'] = False
        auth = EnterpriseEntra(self.auth.tenant, self.auth.audience, str(uuid4()), 'api.example',
                               admin=self.admin.owner.split(':')[-1], admin_type='User')
        signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        auth.keys.get_signing_key_from_jwt = Mock(return_value=SimpleNamespace(key=signing.public_key()))

        def headers(user, role, **membership):
            now = int(time.time())
            claims = dict(iss=auth.issuer, tid=auth.tenant, aud=auth.audience, azp=auth.client, ver='2.0', scp='access_as_user',
                          oid=user.owner.split(':')[-1], roles=[role], iat=now, nbf=now-5, exp=now+300, **membership)
            return {'Authorization':'Bearer '+jwt.encode(claims, signing, algorithm='RS256')}

        return auth, headers

    async def test_signed_scan_delivery_requires_admin_review_and_listener(self):
        import httpx
        from fde import dialogue, enterprise

        self.state.pop('scan_check')
        auth, headers = self.signed_workspace()
        admin = headers(self.admin, auth.ADMIN)
        library, _ = self.pipeline()
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        processing = '/api/knowledge/processing'
        route = processing+'/scan-check'
        command = dict(revision=0, reviewed=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example',
                                     headers={'X-FDE':'workspace'}) as client:
            self.assertEqual((await client.post(route, json=command)).status_code, 401)
            for denied in (headers(self.manager, auth.MANAGER), headers(self.other, auth.ADMIN), headers(self.member, auth.USER)):
                self.assertEqual((await client.post(route, json=command, headers=denied)).status_code, 403)
                self.assertEqual((await client.get(processing, headers=denied)).status_code, 403)
            for extra in (dict(data='ignored'), dict(scanResultType='No threats found'), dict(reviewed=1), dict(revision=False)):
                self.assertEqual((await client.post(route, json={**command, **extra}, headers=admin)).status_code, 422)
            self.assertEqual((await client.post(route, json=dict(command, reviewed=False), headers=admin)).status_code, 409)
            with patch.dict(self.ready, receipts=False):
                self.assertEqual((await client.post(route, json=command, headers=admin)).status_code, 503)
            self.assertFalse(self.copies or self.state.get('scan_check'))
            response = await client.post(route, json=command, headers=admin)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertEqual(response.json()['status'], 'waiting')
            self.assertEqual(set(response.json()), {'revision','status','started','expires','cleanup_pending'})
            self.assertEqual((await client.get(processing, headers=admin)).json()['scan_check'], response.json())
            self.assertEqual((await client.post(route, json=command, headers=admin)).status_code, 409)
            self.assertEqual(len(self.copies), 1)
            self.assertFalse(self.state['policy']['personal_sources'] or self.state['sources'] or self.queue)

    async def test_signed_reader_upload_waits_for_admin_delivery_and_cleanup(self):
        import httpx
        from fde import dialogue, enterprise

        self.state.pop('scan_check')
        auth, headers = self.signed_workspace()
        reader, admin = headers(self.member, auth.USER), headers(self.admin, auth.ADMIN)
        library, worker = self.pipeline()
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        knowledge = '/api/knowledge'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example',
                                     headers={'X-FDE':'workspace'}) as client:
            policy = dict(revision=self.state['policy']['revision'], personal_sources=True)
            (await client.put(knowledge+'/policy', headers=admin, json=policy)).raise_for_status()
            key, revision = self.draft([('Files/approved.png', PNG)])
            upload = f'{knowledge}/sources/{key}/files/0?revision={revision}'
            binary = {**reader, 'Content-Type':'application/octet-stream'}

            async def member_status(verified):
                report = (await client.get(knowledge, headers=reader)).raise_for_status().json()
                self.assertTrue(report['intake']['receipts'])
                self.assertIs(report['delivery_verified'], verified)
                self.assertIs(report['scanner_available'], verified)
                self.assertNotIn('scan_check', report)
                self.assertNotIn(self.topic, str(report))
                if 'scan_check' in self.state:
                    self.assertNotIn(self.state['scan_check']['id'], str(report))
                self.assertEqual(report['sources'][0]['revision'], revision)
                self.assertEqual(report['sources'][0]['status'], 'Awaiting upload')

            with patch.object(self.catalog, 'quarantine', wraps=self.catalog.quarantine) as quarantine:
                await member_status(False)
                self.assertEqual((await client.put(upload, headers=binary, content=PNG)).status_code, 503)
                self.assertFalse(self.copies)
                response = await client.post(knowledge+'/processing/scan-check', headers=admin, json=dict(revision=0, reviewed=True))
                self.assertEqual(response.status_code, 202)
                self.receive = Mock(return_value=('scan-results', str(uuid4()), 'receipt', json.dumps(self.scan_check_event()), 1))
                self.acknowledge = Mock()
                self.assertTrue(await worker.consume('scan-results'))
                await member_status(False)
                self.assertEqual((await client.put(upload, headers=binary, content=PNG)).status_code, 503)
                quarantine.assert_not_called()
                await library.maintain()
                await member_status(True)
                self.assertFalse(self.queue or self.copies)
                uploaded = (await client.put(upload, headers=binary, content=PNG)).raise_for_status().json()
                self.assertEqual(uploaded['status'], 'Quarantined')
                quarantine.assert_called_once()
                self.assertEqual(list(self.copies.values()), [PNG])
                self.assertFalse(uploaded['searchable'] or self.queue)

    async def test_signed_shared_trial_and_group_loss(self):
        import httpx
        import re
        from fde import dialogue, enterprise

        auth, headers = self.signed_workspace()
        publisher = headers(self.manager, auth.MANAGER)
        approver = headers(self.admin, auth.ADMIN)
        reader = headers(self.member, auth.USER, groups=[self.group])
        excluded = headers(self.other, auth.USER)
        overage = headers(self.member, auth.USER, groups=[self.group], _claim_names={'groups':'src1'})
        library, worker = self.pipeline(read_pdf=True)
        model = AsyncMock()
        chat = dialogue.Dialogue(library, model=model, learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example',
                                     headers={'X-FDE':'workspace'}) as client:
            data = enterprise.sample_pdf(verification=True)
            marker, = re.findall(r'FDE-[0-9A-F]{10}', data.decode('latin1'))
            model.generate.return_value = dialogue.GroundedAnswer(claims=[
                dialogue.Claim(text='Verification code: '+marker, citation=2, quote=marker)]), 8
            root = '/api/knowledge/sources'
            draft = await client.post(root, headers=publisher, json=dict(provider='folder', authorize_sample=False))
            key = draft.raise_for_status().json()['id']
            route = root+'/'+key
            file = dict(path='Files/Atlas.pdf', digest=hashlib.sha256(data).hexdigest(), size=len(data))
            edit = dict(revision=1, name='Shared trial', scope='folder-upload', audience='group', group_id='platform',
                        refresh='manual', synthetic=True, files=[file])
            (await client.put(route, headers=publisher, json=edit)).raise_for_status()
            (await client.post(route+'/submit', headers=publisher, json=dict(revision=2, reviewed=True))).raise_for_status()
            review = dict(revision=3, reviewed=True)
            self.assertEqual((await client.post(route+'/approve', headers=publisher, json=review)).status_code, 404)
            self.assertFalse(self.copies or self.queue)
            approved = (await client.post(route+'/approve', headers=approver, json=review)).raise_for_status().json()
            upload = await client.put(route+f"/files/0?revision={approved['revision']}", content=data,
                                      headers={**publisher, 'Content-Type':'application/octet-stream'})
            self.assertEqual(upload.raise_for_status().json()['status'], 'Quarantined')
            self.assertTrue(self.scan(key))
            publish = dict(revision=self.state['sources'][key]['revision'], reviewed=True)
            (await client.post(route+'/publish', headers=publisher, json=publish)).raise_for_status()
            await worker.process(self.queue.pop())
            await library.maintain()
            library.index.retrieve.reset_mock()
            source, = (await client.get('/api/chat', headers=reader)).raise_for_status().json()['libraries']
            revision = source['revision']
            pins = {key:revision}
            (await client.put('/api/chat/collections', headers=reader, json=dict(name='Shared', sources=pins))).raise_for_status()
            question = dict(question='What is the verification code under Backup retention?', sources=pins)
            turns = '/api/chat/turns'
            turn = (await client.post(turns, headers=reader, json=question)).raise_for_status().json()['id']
            await chat.turns[turn].task
            result = (await client.get(turns+'/'+turn, headers=reader)).raise_for_status().json()
            self.assertEqual(result['claims'][0]['quote'], marker)
            self.assertEqual(result['citations'][1]['location'], 'p. 2')
            original = route+f'/original/0?revision={revision}'
            self.assertEqual((await client.get(original, headers=reader)).raise_for_status().content, data)
            for denied in (excluded, overage, headers(self.member, auth.USER)):
                choices = (await client.get('/api/chat', headers=denied)).raise_for_status().json()
                self.assertFalse(choices['libraries'] or choices['collections'])
                for url in (original, route+f'/preview?revision={revision}', turns+'/'+turn):
                    self.assertEqual((await client.get(url, headers=denied)).status_code, 404)
                self.assertEqual((await client.post(turns, headers=denied, json=question)).status_code, 404)
            self.assertNotIn(turn, chat.turns)
            library.index.retrieve.assert_awaited_once()
            model.generate.assert_awaited_once()

    async def test_index_recheck_requires_approval_and_withdraws_only_confirmed_mismatch(self):
        from fastapi import HTTPException
        from fde.onboarding import SourceCommand

        library, key, revision = await self.published_graph()
        self.catalog.remember(self.member, 'Recovery', {key:revision})
        command = SourceCommand(revision=revision, reviewed=True)
        library.index.verify_documents.reset_mock()
        for user, request in [(self.other, command), (self.member, SourceCommand(revision=revision)),
                              (self.member, SourceCommand(revision=revision-1, reviewed=True))]:
            with self.assertRaises(HTTPException):
                await library.recheck_index(user, key, request)
        library.index.verify_documents.assert_not_awaited()
        before = self.state['sources'][key]['last_success']
        with patch('fde.azure_library.now', return_value='2030-01-01T00:00:00+00:00'):
            result = await library.recheck_index(self.member, key, command)
        self.assertTrue(result['verified'])
        self.assertEqual(result['chunks'], 2)
        library.index.verify_documents.assert_awaited_once()
        source, = self.catalog.listing()['sources']
        self.assertEqual(source['search']['checked_at'], result['checked_at'])
        self.assertEqual((source['last_success'], source['revision']), (before, revision))
        self.assertNotIn('checked_at', str(library.choices(self.member)))
        library.index.verify_documents.side_effect = ingestion.IngestionError('search_unavailable')
        with self.assertRaises(HTTPException) as unavailable:
            await library.recheck_index(self.member, key, command)
        self.assertEqual(unavailable.exception.status_code, 503)
        self.assertTrue(self.catalog.saved(self.member))
        self.assertEqual(self.catalog.listing()['sources'][0]['search']['checked_at'], result['checked_at'])
        library.index.verify_documents.side_effect = ingestion.IngestionError('index_readback_mismatch')
        self.assertFalse((await library.recheck_index(self.member, key, command))['verified'])
        row = self.state['sources'][key]
        self.assertEqual(row['status'], 'Processing failed')
        self.assertNotIn('receipt', row)
        self.assertFalse(self.catalog.saved(self.member))
        with self.assertRaises(HTTPException):
            library.resolve(self.member, {key:revision})

    async def test_recheck_withdraws_broken_foundry_binding_before_document_access(self):
        from fde.onboarding import SourceCommand

        library, key, revision = await self.published_graph()
        self.catalog.remember(self.member, 'Recovery', {key:revision})
        library.index.verify_documents.reset_mock()
        library.index.inspect_binding.side_effect = ingestion.IngestionError('search_binding_changed')
        command = SourceCommand(revision=revision, reviewed=True)
        result = await library.recheck_index(self.member, key, command)
        self.assertEqual(result, dict(verified=False))
        library.index.inspect_binding.assert_awaited_once()
        library.index.verify_documents.assert_not_awaited()
        self.assertFalse(self.catalog.saved(self.member))
        self.assertFalse(library.choices(self.member))
        self.assertNotIn('receipt', self.state['sources'][key])
        self.assertEqual(self.state['sources'][key]['files'][0]['reason'], 'search_binding_changed')

    async def test_search_capacity_requires_admin_and_returns_only_aggregate_counters(self):
        import httpx
        from fde import dialogue, enterprise
        from fde.foundry_index import FoundryIndex
        from fde.identity import EnterpriseEntra

        auth = EnterpriseEntra(self.auth.tenant, self.auth.audience, str(uuid4()), 'api.example',
                               admin=self.admin.owner.split(':')[-1], admin_type='User')
        auth.verify = Mock(return_value=self.member)
        library, _ = self.pipeline()
        config = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='configuration')))
        reader = SimpleNamespace(get_token=AsyncMock())
        counters = dict(documentCount=dict(usage=0, quota=None), indexesCount=dict(usage=0, quota=15),
                        storageSize=dict(usage=0, quota=15*1024**3), vectorIndexSize=dict(usage=0, quota=5*1024**3),
                        extra=dict(description='not for release'))

        def read(request):
            self.assertEqual(request.method, 'GET')
            self.assertEqual(str(request.url), 'https://example-search.search.windows.net/servicestats?api-version=2026-10-01')
            self.assertEqual(request.headers['authorization'], 'Bearer configuration')
            self.assertNotIn('api-key', request.headers)
            self.assertFalse(request.content)
            return httpx.Response(200, json=dict(counters=counters, endpoint='not for release'))

        library.index = FoundryIndex('example-search', 'example-model', configuration=config, reader=reader,
                                     writer=None, embeddings=None, transport=httpx.MockTransport(read))
        self.addAsyncCleanup(library.index.close)
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        url = '/api/knowledge/search-capacity'
        headers = {'Authorization':'Bearer test-only', 'X-FDE':'workspace'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example', headers=headers) as client:
            self.assertEqual((await client.get(url)).status_code, 403)
            config.get_token.assert_not_awaited()
            auth.verify.return_value = self.admin
            response = (await client.get(url)).raise_for_status()
            self.assertEqual(response.headers['cache-control'], 'no-store')
            report = response.json()
            self.assertEqual(report['status'], 'unknown')
            self.assertEqual(report['missing'], ['knowledgeSourcesCount','knowledgeBasesCount'])
            self.assertIsNone(report['counters']['knowledgeBasesCount']['usage'])
            self.assertEqual(report['counters']['indexesCount'], {'usage':0, 'quota':15})
            self.assertNotIn('not for release', response.text)
            config.get_token.assert_awaited_once_with('https://search.azure.com/.default')
            with patch.dict(counters['indexesCount'], usage=15):
                self.assertEqual((await client.get(url)).json()['status'], 'full')
            config.get_token.side_effect = RuntimeError('not for release')
            failed = await client.get(url)
            self.assertEqual(failed.status_code, 503)
            self.assertNotIn('not for release', failed.text)
        reader.get_token.assert_not_awaited()
        self.assertFalse(self.copies or self.queue)

    async def test_cleanup_retry_does_not_block_later_versions_or_identify_files(self):
        from fastapi import HTTPException
        from fde.onboarding import SourceCommand

        library, _ = self.pipeline()
        with self.assertRaises(HTTPException) as denied:
            self.catalog.processing_status()
        self.assertEqual(denied.exception.status_code, 403)
        for name in ('private-one', 'private-two'):
            key, revision = self.draft([(f'Files/{name}.png', PNG)])
            uploaded = self.catalog.quarantine(key, revision, 0, PNG)
            self.as_user(self.admin)
            with patch('fde.azure_catalog.time', return_value=time.time()+605):
                status = self.catalog.processing_status()
                self.assertEqual((status['quarantined'], status['overdue']), (1, 1))
                for sensitive in (key, name, self.member.owner, self.partition, uploaded['files'][0]['digest']):
                    self.assertNotIn(sensitive, str(status))
            self.as_user(self.member)
            self.catalog.change(key, 'disconnect', SourceCommand(revision=uploaded['revision']))
        self.as_user(self.admin)
        with patch.object(self.originals, 'remove', side_effect=TimeoutError), self.assertRaises(TimeoutError):
            await library.maintain()
        pending = self.catalog.processing_status()
        self.assertEqual((pending['cleanup'], pending['retrying']), (2, 1))
        await library.maintain()
        await library.maintain()
        self.assertEqual(len(self.copies), 1)
        retry, = self.state['retired']
        self.assertNotEqual(retry['id'], key)
        with patch('fde.azure_catalog.time', return_value=retry['retry_after']+1):
            await library.maintain()
        self.assertFalse(self.copies)
        self.assertEqual(self.catalog.processing_status()['cleanup'], 0)

    async def test_late_negative_scan_retires_exact_published_version(self):
        from fastapi import HTTPException
        from fde.onboarding import SourceCommand

        library, key, revision = await self.published_graph()
        _, worker = self.pipeline()
        self.catalog.remember(self.member, 'Recovery', {key:revision})
        row = self.state['sources'][key]
        ref = row['files'][1]['copy']
        self.assertEqual(len(self.copies), 3)
        self.assertTrue(self.scan(key, 1, scanResultType='Malicious'))
        rejected = self.state['sources'][key]
        self.assertEqual(rejected['status'], 'Rejected')
        self.assertFalse(any('proof' in item or 'copy' in item for item in rejected['files']))
        self.assertFalse(self.catalog.saved(self.member))
        self.assertFalse(library.choices(self.member))
        with self.assertRaises(HTTPException):
            library.original(self.member, key, revision, 0)
        replay = dict(blobUri=f'https://synthetic.blob.core.windows.net/originals/{self.partition}/'+ref['key'],
                      eTag='0x123', scanResultType='No threats found', scanResultDetails={'sha256':ref['digest']})
        event = dict(topic=self.topic, eventType='Microsoft.Security.MalwareScanningResult', dataVersion='1.0', data=replay)
        self.assertFalse(self.catalog.record_event(json.dumps(event), self.topic))
        self.assertEqual(self.state['sources'][key]['status'], 'Rejected')
        self.catalog.change(key, 'disconnect', SourceCommand(revision=rejected['revision']))
        self.assertEqual(len(self.state['retired']), 1)
        worker.purge_analysis()
        await library.maintain()
        self.assertFalse(self.copies)
        self.assertFalse(self.state['retired'])
        library.index.retire.assert_awaited_once_with(self.catalog.scope(row))

    async def test_publication_handoff_survives_gateway_restart_and_duplicate_receipt(self):
        from fde.azure_library import AzureLibrary, DISPATCH_SECONDS
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = b'Name,Days\nDaily,31\n'
        key, revision = self.draft([('Files/example.csv', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        current = self.state['sources'][key]['revision']
        job, _, _ = library.reserve(key, SourceCommand(revision=current, reviewed=True))
        restarted = AzureLibrary(self.catalog, library.analysis, library.index)
        await restarted.maintain()
        self.assertFalse(self.queue)
        pending, = self.catalog.listing()['sources']
        self.assertEqual(pending['handoff'], 'pending')
        self.assertNotIn(job, str(pending))
        due = self.state['sources'][key]['dispatch']['after']
        with patch('fde.azure_library.time', return_value=due), patch.object(self, 'send', side_effect=TimeoutError):
            await restarted.maintain()
            await restarted.maintain()
        self.assertEqual(self.state['sources'][key]['dispatch']['attempt'], 2)
        with patch('fde.azure_library.time', return_value=due+DISPATCH_SECONDS):
            await restarted.maintain()
            await restarted.maintain()
        self.assertEqual(self.queue, [job])
        self.assertNotIn('dispatch', self.state['sources'][key])
        self.assertEqual(self.catalog.listing()['sources'][0]['handoff'], 'queued')
        await worker.process(job)
        self.assertNotIn('handoff', self.catalog.listing()['sources'][0])
        self.receive = Mock(return_value=('ingestion', str(uuid4()), 'receipt', job, 4))
        self.acknowledge = Mock()
        await worker.consume('ingestion')
        self.assertEqual(self.state['sources'][key]['status'], 'Verifying')
        await restarted.maintain()
        self.assertEqual(self.state['sources'][key]['status'], 'Ready')
        library.index.write_documents.assert_awaited_once()

    async def test_unavailable_queue_has_a_bounded_retry_and_never_publishes(self):
        from fde.azure_library import MAX_DISPATCH_ATTEMPTS
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = b'Name,Days\nDaily,31\n'
        key, revision = self.draft([('Files/example.csv', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        with patch.object(self, 'send', side_effect=TimeoutError) as send:
            await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
            job = self.state['sources'][key]['job']
            for _ in range(MAX_DISPATCH_ATTEMPTS):
                with patch('fde.azure_library.time', return_value=self.state['sources'][key]['dispatch']['after']):
                    await library.maintain()
            self.assertEqual(send.call_count, MAX_DISPATCH_ATTEMPTS)
        row = self.state['sources'][key]
        self.assertEqual((row['status'], row['files'][0]['reason']), ('Processing failed', 'queue_unavailable'))
        await worker.process(job)
        library.index.write_documents.assert_not_awaited()
        self.assertFalse(library.choices(self.member))

    async def test_disconnect_during_definition_creation_retires_last(self):
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = b'Name,Days\nFirst,21\n'
        key, revision = self.draft([('Files/example.csv', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        creating, release = asyncio.Event(), asyncio.Event()
        operations = []

        async def prepare(scope, *, authorize):
            await authorize()
            creating.set()
            await release.wait()
            operations.append(('create', scope.name))

        library.index.prepare.side_effect = prepare
        library.index.retire.side_effect = lambda scope: operations.append(('retire', scope.name))
        command = SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True)
        work = asyncio.create_task(library.publish(key, command))
        await asyncio.wait_for(creating.wait(), 3)
        row = self.state['sources'][key]
        self.catalog.change(key, 'disconnect', SourceCommand(revision=row['revision']))
        cleanup = asyncio.create_task(library.maintain())
        release.set()
        await asyncio.gather(work, cleanup)
        self.assertEqual(operations, [('create',row['index']), ('retire',row['index'])])
        self.assertFalse(self.queue)
        library.index.write_documents.assert_not_awaited()
        self.assertFalse(self.copies)

    async def test_reviewed_retrieval_retry_rechecks_saved_version_without_reindexing(self):
        from fastapi import HTTPException
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = pdf()
        key, revision = self.draft([('Files/synthetic.pdf', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)

        def command(reviewed=True):
            return SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=reviewed)

        await library.publish(key, command())
        await worker.process(self.queue.pop())
        row = self.state['sources'][key]
        saved = row['analysis'], row['index'], row['version']
        with patch.object(library.index, 'retrieve', side_effect=ingestion.IngestionError('verification_failed')):
            await library.maintain()
        self.assertEqual(self.state['sources'][key]['files'][0]['reason'], 'retrieval_not_verified')
        with self.assertRaises(HTTPException):
            await library.publish(key, command(False))
        self.as_user(self.other)
        with self.assertRaises(HTTPException):
            await library.publish(key, command())
        self.as_user(self.member)
        approved = command()
        self.assertEqual((await library.publish(key, approved))['status'], 'Verifying')
        with self.assertRaises(HTTPException):
            await library.publish(key, approved)
        self.assertFalse(library.choices(self.member))
        hit = [library.index.records[0]['id']]
        with patch.object(library.index, 'retrieve', side_effect=[hit, [], hit]), self.assertLogs('fde.publication', 'INFO') as captured:
            await library.maintain()
        row = self.state['sources'][key]
        self.assertEqual(row['files'][0]['reason'], 'probe_audience_failed')
        self.assertNotIn('receipt', row)
        self.assertFalse(library.choices(self.member))
        log = '\n'.join(captured.output)
        self.assertIn('probe=denied_audience', log)
        self.assertNotIn(key, log)
        self.assertNotIn(hit[0], log)
        await library.publish(key, command())
        await library.maintain()
        row = self.state['sources'][key]
        self.assertEqual((row['analysis'], row['index'], row['version']), saved)
        self.assertEqual(row['status'], 'Ready')
        self.assertFalse(row['files'][0].get('reason'))
        self.assertFalse(self.queue)
        library.index.write_documents.assert_awaited_once()
        library.index.prepare.assert_awaited_once()
        self.assertEqual(library.index.verify_documents.await_count, 3)
        self.assertEqual(library.index.retrieve.await_count, 3)
        self.assertFalse(library.choices(self.other))

    async def test_failed_probe_blocks_azure_release(self):
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        data = b'Class,Days\nStandard,35\n'
        key, revision = self.draft([('Files/one.csv', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        job, = self.queue
        await worker.process(job)
        library.index.retrieve = AsyncMock(return_value=[library.index.records[0]['id']])
        await library.verify_job(job)
        self.assertEqual(self.state['sources'][key]['status'], 'Processing failed')
        self.assertEqual(self.state['sources'][key]['files'][0]['reason'], 'probe_source_failed')
        self.assertFalse(library.choices(self.member))
        self.catalog.change(key, 'disconnect', SourceCommand(revision=self.state['sources'][key]['revision']))
        self.assertEqual(len(self.state['retired']), 1)
        worker.purge_analysis()
        await library.maintain()
        self.assertFalse(self.copies)
        self.assertFalse(self.state['retired'])
        library.index.retire.assert_awaited_once()

    async def test_location_request_routes_do_not_grant_provider_access(self):
        import httpx
        from fde import dialogue, enterprise, external
        from fde.identity import EnterpriseEntra

        auth = EnterpriseEntra(self.auth.tenant, self.auth.audience, str(uuid4()), 'api.example',
                               admin=self.admin.owner.split(':')[-1], admin_type='User')
        auth.verify = Mock(return_value=self.manager)
        trust = external.ConnectorTrust(sharepoint_host='example.sharepoint.com')
        connector = external.ExternalSources(auth, {}, trust=trust)
        self.catalog.connectors = connector
        library, _ = self.pipeline()
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        headers = {'Authorization':'Bearer publisher-test-only', 'X-FDE':'workspace'}
        base = '/api/knowledge/locations'
        lookup = dict(provider='sharepoint', drive='drive', path='Engineering/Runbooks', reviewed=True)
        target = dict(site=str(uuid4()), drive='drive', folder='runbooks', parent='engineering')
        connector.lookup_drive = Mock(side_effect=lambda request, user: target.copy())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example', headers=headers) as client:
            for invalid in (dict(path='../outside'), dict(publisher=str(uuid4())), dict(host='elsewhere.invalid')):
                self.assertEqual((await client.post(base+'/resolve', json=dict(lookup, **invalid))).status_code, 422)
            auth.verify.return_value = self.member
            self.assertEqual((await client.post(base+'/resolve', json=lookup)).status_code, 403)
            connector.lookup_drive.assert_not_called()
            auth.verify.return_value = self.manager
            checked = (await client.post(base+'/resolve', json=lookup)).raise_for_status()
            self.assertEqual(checked.headers['cache-control'], 'no-store')
            self.assertNotIn(lookup['path'], checked.text)
            self.assertNotIn('publisher-test-only', checked.text)
            body = dict(lookup=lookup, title='Team runbooks', snapshot=checked.json()['snapshot'], reviewed=True)
            sent = (await client.post(base+'/requests', json=body)).raise_for_status().json()
            self.assertEqual(connector.lookup_drive.call_count, 2)
            self.assertNotIn('publisher-test-only', str(self.state))
            row, = (await client.get('/api/knowledge')).raise_for_status().json()['location_requests']
            self.assertTrue(row['mine'])
            location = dict(name=sent['name'], title=body['title'], provider='sharepoint', publisher=row['publisher'],
                            approval='test-approved', synthetic=True, conditional_access_reviewed=True, uniform_access=True,
                            unlabelled=True, **row['target'])
            grant = dict(revision=0, location=location, reviewed=True, request_snapshot=row['snapshot'])
            self.assertEqual((await client.post(base, json=grant)).status_code, 409)
            auth.verify.return_value = self.admin
            dismissed = await client.post(base+'/requests/'+sent['name']+'/dismiss', json=dict(snapshot=row['snapshot'], reviewed=True))
            self.assertTrue(dismissed.raise_for_status().json()['removed'])
            self.assertEqual((await client.post(base, json=grant)).status_code, 409)
            self.assertFalse(self.state['sources'] or self.state.get('locations') or self.copies or self.queue)

    async def test_sharepoint_site_picker_requires_publisher_and_independent_approval(self):
        import httpx
        from fde import dialogue, enterprise, external

        auth, headers = self.signed_workspace()
        publisher = headers(self.manager, auth.MANAGER)
        admin = headers(self.admin, auth.ADMIN)
        trust = external.ConnectorTrust(sharepoint_host='example.sharepoint.com')
        connector = external.ExternalSources(auth, {}, trust=trust)
        self.catalog.connectors = connector
        library, _ = self.pipeline()
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        base = '/api/knowledge/locations'
        route = base+'/sharepoint/libraries'
        site, web = str(uuid4()), str(uuid4())
        url = 'https://example.sharepoint.com/teams/Platform'
        lookup = dict(url=url, reviewed=True)
        choice = dict(drive='b!docs', name='Runbooks', snapshot='a'*64)
        proof = dict(site_url=url, web=web, name=choice['name'])
        connector.site_libraries = Mock(return_value=dict(site=site, web=web, libraries=[choice]))
        connector.lookup_drive = Mock(side_effect=lambda request, user: dict(site=site, drive='b!docs', folder='selected',
                                                                           parent='parent', library=proof.copy()))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example',
                                     headers={'X-FDE':'workspace'}) as client:
            for denied in (admin, headers(self.member, auth.USER)):
                self.assertEqual((await client.post(route, headers=denied, json=lookup)).status_code, 403)
            self.assertEqual((await client.post(route, headers=publisher, json=dict(lookup, reviewed=False))).status_code, 403)
            self.assertEqual((await client.post(route, headers=publisher, json=dict(lookup, host='other'))).status_code, 422)
            connector.site_libraries.assert_not_called()
            response = (await client.post(route, headers=publisher, json=lookup)).raise_for_status()
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertEqual(response.json()['libraries'], [choice])
            self.assertFalse(self.state.get('location_requests') or self.state.get('locations'))
            folder = dict(provider='sharepoint', drive=choice['drive'], path='Team/Guides', reviewed=True,
                          site_url=url, library_snapshot=choice['snapshot'])
            resolved = (await client.post(base+'/resolve', headers=publisher, json=folder)).raise_for_status().json()
            proposal = dict(lookup=folder, title='Platform guides', snapshot=resolved['snapshot'], reviewed=True)
            with patch.dict(proof, name='Other'):
                self.assertEqual((await client.post(base+'/requests', headers=publisher, json=proposal)).status_code, 409)
            (await client.post(base+'/requests', headers=publisher, json=proposal)).raise_for_status()
            pending, = (await client.get('/api/knowledge', headers=admin)).json()['location_requests']
            target = pending['target']
            self.assertEqual(target['library'], proof)
            self.assertNotIn(folder['path'], str(pending))
            location = dict(target, name=pending['name'], provider='sharepoint', publisher=pending['publisher'],
                            title=pending['title'], approval='verified-site', synthetic=True, conditional_access_reviewed=True,
                            uniform_access=True, unlabelled=True)
            grant = dict(revision=0, location=location, reviewed=True, request_snapshot=pending['snapshot'])
            for swapped in (dict(drive='b!elsewhere'), dict(library=None), dict(library=dict(proof, web=str(uuid4())))):
                changed = dict(grant, location=dict(location, **swapped))
                self.assertEqual((await client.post(base, headers=admin, json=changed)).status_code, 409)
            (await client.post(base, headers=admin, json=grant)).raise_for_status()
            self.assertEqual(self.state['locations'][pending['name']], location)
            approved, = (await client.get(base, headers=admin)).json()['locations']
            self.assertEqual(approved['target']['library'], proof)
            self.assertFalse(self.state['sources'] or self.copies or self.queue)

    def test_repository_location_request_tracks_mapped_publisher(self):
        from fastapi import HTTPException
        from fde.enterprise import LocationDraft
        from fde.external import ConnectorTrust, ExternalSources, LocationRequest, RegisterLocation, RepositoryLookup

        publisher = self.manager.owner.split(':')[-1]
        reader = self.member.owner.split(':')[-1]
        trust = ConnectorTrust(github_installation=123, github_users={publisher:12, reader:13})
        self.catalog.connectors = ExternalSources(self.auth, {}, trust=trust)
        lookup = RepositoryLookup(provider='github', repository='example/app', branch='main', folder='docs', reviewed=True)
        target = dict(repository=lookup.repository, repository_id=9, installation=123, branch='main', folder='docs')
        git = dict(commit='a'*40, tree='b'*40)
        self.catalog.connectors.lookup_repository = Mock(return_value=dict(target, git=git))
        self.assertFalse(self.catalog.listing()['requestable'])
        with self.assertRaises(HTTPException):
            self.catalog.resolve_location(lookup)
        self.catalog.connectors.lookup_repository.assert_not_called()
        self.as_user(self.manager)
        self.assertEqual(self.catalog.listing()['requestable'], {'github':123})
        checked = self.catalog.resolve_location(lookup)
        request = LocationRequest(lookup=lookup, title='Product docs', snapshot=checked['snapshot'], reviewed=True)
        for change in (dict(commit='c'*40), dict(tree='d'*40)):
            with patch.dict(git, change), self.assertRaises(HTTPException) as stale:
                self.catalog.request_location(request)
            self.assertEqual(stale.exception.status_code, 409)
            self.assertFalse(self.state.get('location_requests'))
        sent = self.catalog.request_location(request)
        self.as_user(self.admin)
        entry, = self.catalog.listing()['location_requests']
        self.assertEqual(entry['target']['git'], git)
        self.assertNotIn(reader, str(entry))
        self.assertNotIn('binding', entry)
        location = dict(name=sent['name'], provider='github', title='Product docs', approval='reviewed-1', publisher=publisher,
                        readers={publisher:12, reader:13}, synthetic=True, **target)
        grant = dict(revision=0, location=location, reviewed=True, request_snapshot=entry['snapshot'])
        pending = self.state['location_requests'][sent['name']]
        for proof in (None, dict(git, commit='c'*40)):
            with patch.dict(pending, git=proof):
                if not proof:
                    stale, = self.catalog.listing()['location_requests']
                    self.assertFalse(stale['current'])
                    self.assertNotIn('target', stale)
                with self.assertRaises(HTTPException):
                    self.catalog.register_location(RegisterLocation(**grant))
        with patch.dict(trust.github_users, {publisher:14}):
            stale, = self.catalog.listing()['location_requests']
            self.assertFalse(stale['current'])
            self.assertNotIn('target', stale)
            with self.assertRaises(HTTPException):
                self.catalog.register_location(RegisterLocation(**dict(grant, location=dict(location, readers={publisher:14}))))
        with self.assertRaises(HTTPException):
            self.catalog.register_location(RegisterLocation(**dict(grant, location=dict(location, folder='other'))))
        self.catalog.register_location(RegisterLocation(**grant))
        self.assertFalse(self.catalog.listing()['approved_locations'])
        self.as_user(self.member)
        self.assertFalse(self.catalog.listing()['approved_locations'])
        self.as_user(self.manager)
        self.assertEqual(self.catalog.listing()['providers']['github']['audiences'], ['group'])
        approved, = self.catalog.listing()['approved_locations']
        self.assertEqual(approved['name'], sent['name'])
        self.assertEqual(approved['target']['reader_count'], 2)
        self.assertNotIn('git', approved['target'])
        self.assertNotIn(reader, str(approved))
        self.assertFalse(self.state['sources'] or self.queue or self.copies)
        with self.assertRaises(HTTPException) as duplicate:
            self.catalog.request_location(request)
        self.assertEqual(duplicate.exception.status_code, 409)
        self.assertFalse(self.catalog.listing()['location_requests'])
        draft = LocationDraft(provider='github', authorize_sample=False, snapshot=approved['snapshot'])
        with patch.dict(self.state['locations'][sent['name']], branch='other'), self.assertRaises(HTTPException):
            self.catalog.authorize(draft, location=sent['name'])
        self.as_user(self.member)
        with self.assertRaises(HTTPException):
            self.catalog.authorize(draft, location=sent['name'])
        self.assertFalse(self.state['sources'])
        self.as_user(self.manager)
        source = self.catalog.authorize(draft, location=sent['name'])
        self.assertEqual((source['scope'], source['status'], source['target']['branch']), (sent['name'], 'Draft', 'main'))
        self.assertFalse(source['searchable'] or self.queue or self.copies)

    def test_many_location_requests_keep_duplicate_and_expiry_checks(self):
        from fastapi import HTTPException
        from fde.external import ConnectorTrust, DriveLookup, ExternalSources, LocationRequest

        trust = ConnectorTrust(onedrive_host='example-my.sharepoint.com')
        connector = ExternalSources(self.auth, {}, trust=trust)
        self.catalog.connectors = connector
        site = str(uuid4())
        connector.lookup_drive = Mock(side_effect=lambda lookup, user:dict(site=site, drive=lookup.drive,
                                                                         parent='parent', folder=lookup.path))

        def send(path):
            lookup = DriveLookup(provider='onedrive', drive='drive', path=path, reviewed=True)
            proof = self.catalog.resolve_location(lookup)
            return self.catalog.request_location(LocationRequest(lookup=lookup, title=path, snapshot=proof['snapshot'], reviewed=True))

        pending = [send(f'folder{number}') for number in range(21)]
        self.assertEqual(len(self.catalog.listing()['location_requests']), len(pending))
        with self.assertRaises(HTTPException) as duplicate:
            send('folder20')
        self.assertEqual(duplicate.exception.status_code, 409)
        with patch('fde.azure_catalog.time', return_value=max(entry['expires'] for entry in pending)):
            self.assertFalse(self.catalog.listing()['location_requests'])
            new = send('folder20')
            self.assertEqual(list(self.state['location_requests']), [new['name']])
        self.as_user(self.other)
        self.assertFalse(self.catalog.listing()['location_requests'])
        send('folder20')
        self.assertEqual(len(self.state['location_requests']), 2)

    async def test_publisher_location_requests_are_separate_from_approved_scopes(self):
        from fastapi import HTTPException
        from fde.external import ConnectorTrust, DismissLocation, DriveLookup, ExternalSources, LocationRequest, RegisterLocation
        from fde.onboarding import ConnectorPolicy

        trust = ConnectorTrust(onedrive_host='example-my.sharepoint.com', sharepoint_host='example.sharepoint.com')
        connector = ExternalSources(self.auth, {}, trust=trust)
        self.catalog.connectors = connector
        folder = dict(drive='drive', site=str(uuid4()), folder='folder', parent='parent')
        connector.lookup_drive = Mock(side_effect=lambda lookup, user: folder.copy())
        lookup = DriveLookup(provider='onedrive', drive='drive', path='Synthetic notes', reviewed=True)
        self.assertEqual(self.catalog.listing()['requestable'], {'onedrive':trust.onedrive_host})
        for change in (dict(reviewed=False), dict(provider='sharepoint')):
            with self.assertRaises(HTTPException):
                self.catalog.resolve_location(lookup.model_copy(update=change))
        connector.lookup_drive.assert_not_called()
        before = deepcopy(self.state)
        checked = self.catalog.resolve_location(lookup)
        self.assertEqual(self.state, before)
        request = LocationRequest(title='Recovery', lookup=lookup, snapshot=checked['snapshot'], reviewed=True)
        with patch.dict(folder, parent='other'), self.assertRaises(HTTPException):
            self.catalog.request_location(request)
        self.assertEqual(self.state, before)
        sent = self.catalog.request_location(request)
        pending, = self.catalog.listing()['location_requests']
        self.assertTrue(pending['mine'])
        self.assertNotIn(lookup.path, str(self.state))
        self.assertFalse(self.catalog.listing()['providers']['onedrive']['audiences'])
        with self.assertRaises(HTTPException):
            self.catalog.request_location(request)
        dismiss = DismissLocation(snapshot=pending['snapshot'], reviewed=True)
        self.as_user(self.other)
        self.assertFalse(self.catalog.listing()['location_requests'])
        with self.assertRaises(HTTPException):
            self.catalog.dismiss_location(sent['name'], dismiss)
        self.as_user(self.admin)
        approval, = self.catalog.listing()['location_requests']
        self.assertFalse(approval['mine'])
        self.assertEqual(approval['publisher'], self.member.owner.split(':')[-1])
        location = dict(name=sent['name'], title='Recovery', provider='onedrive', publisher=approval['publisher'],
                        approval='approved-test', synthetic=True, conditional_access_reviewed=True, uniform_access=True,
                        unlabelled=True, **checked['target'])
        registration = RegisterLocation(revision=0, reviewed=True, location=location, request_snapshot=approval['snapshot'])
        for change in (dict(request_snapshot=None), dict(request_snapshot='0'*64), dict(location=dict(location, parent='other'))):
            with self.assertRaises(HTTPException):
                self.catalog.register_location(RegisterLocation(**{**registration.model_dump(), **change}))
        with patch('fde.azure_catalog.time', return_value=sent['expires']), self.assertRaises(HTTPException):
            self.catalog.register_location(registration)
        self.catalog.register_location(registration)
        self.assertFalse(self.catalog.listing()['location_requests'])
        self.as_user(self.member)
        self.assertEqual(self.catalog.listing()['providers']['onedrive']['audiences'], ['personal'])
        approved, = self.catalog.listing()['approved_locations']
        self.assertEqual(approved['target']['folder'], 'folder')
        self.assertFalse(self.state['sources'] or self.copies or self.queue)
        folder['folder'] = 'another'
        another = request.model_copy(update=dict(snapshot=self.catalog.resolve_location(lookup)['snapshot']))
        self.catalog.request_location(another)
        pending, = self.catalog.listing()['location_requests']
        self.catalog.dismiss_location(pending['name'], DismissLocation(snapshot=pending['snapshot'], reviewed=True))
        self.assertFalse(self.catalog.listing()['location_requests'])
        self.catalog.request_location(another)
        self.as_user(self.admin)
        self.catalog.set_policy(ConnectorPolicy(revision=1, personal_sources=False))
        self.assertFalse(self.catalog.listing()['location_requests'])
        self.as_user(self.member)
        self.assertFalse(self.catalog.listing()['approved_locations'])

    def test_many_approved_locations_still_validate_each_reader(self):
        from fde.external import ConnectorTrust, ExternalSources, RegisterLocation, approved_locations

        readers = {str(uuid4()): number+1 for number in range(101)}
        trust = ConnectorTrust(github_installation=9, github_users=readers)
        self.catalog.connectors = ExternalSources(self.auth, {}, trust=trust)
        self.as_user(self.admin)
        entries = []
        for number in range(21):
            entry = dict(name=f'docs{number}', title='Docs', provider='github', publisher=next(iter(readers)),
                         approval='approved-test', synthetic=True, repository='example/app', repository_id=2,
                         installation=9, folder=f'docs{number}', branch='main', readers=readers)
            self.catalog.register_location(RegisterLocation(revision=number, location=entry, reviewed=True))
            entries.append(entry)
        self.assertEqual(len(self.catalog.location_registry()['locations']), 21)
        self.assertEqual(len(approved_locations(json.dumps(entries))), 21)
        with self.assertRaises(ValueError):
            approved_locations(json.dumps(entries+[entries[-1]]))
        with self.assertRaises(ValueError):
            ConnectorTrust(github_installation=9, github_users={**readers, str(uuid4()):1})

    async def test_administrator_registers_and_revokes_bounded_locations(self):
        from fastapi import HTTPException
        from fde.azure_catalog import AzureCatalog
        from fde.external import ConnectorTrust, ExternalSources, RegisterLocation
        from fde.onboarding import Authorization, SourceCommand, SourceEdit

        publisher = self.member.owner.split(':')[-1]
        trust = ConnectorTrust(onedrive_host='example-my.sharepoint.com', github_installation=9, github_users={publisher:121})
        self.catalog.connectors = ExternalSources(self.auth, {}, trust=trust)
        location = dict(name='recovery', title='Recovery notes', provider='onedrive', publisher=publisher,
                        approval='approved-test', synthetic=True, site=str(uuid4()), drive='drive', folder='folder', parent='parent',
                        permission='Files.SelectedOperations.Selected', download_host=trust.onedrive_host,
                        conditional_access_reviewed=True, uniform_access=True, unlabelled=True)
        request = RegisterLocation(revision=0, location=location, reviewed=True)
        with self.assertRaises(HTTPException):
            self.catalog.register_location(request)
        self.assertFalse(self.catalog.listing()['providers']['onedrive']['audiences'])
        self.as_user(self.admin)
        self.assertFalse(self.catalog.location_registry()['locations'])
        for change in [dict(reviewed=False), dict(location=dict(location, download_host='another.sharepoint.com'))]:
            with self.assertRaises(HTTPException):
                self.catalog.register_location(RegisterLocation(**{**request.model_dump(), **change}))
        repo = dict(name='docs', title='Docs', provider='github', publisher=publisher, approval='approved-test', synthetic=True,
                    repository='example/app', repository_id=2, installation=9, folder='docs', branch='main', readers={publisher:122})
        with self.assertRaises(HTTPException):
            self.catalog.register_location(RegisterLocation(revision=0, location=repo, reviewed=True))
        self.catalog.register_location(request)
        with self.assertRaises(HTTPException):
            self.catalog.register_location(request)
        before = self.catalog.location_registry()['locations'][0]
        self.assertEqual(before['target'], {key:location[key] for key in
                 ('site', 'drive', 'parent', 'folder', 'download_host', 'approval', 'permission')})
        self.as_user(self.other)
        self.assertFalse(self.catalog.listing()['providers']['onedrive']['audiences'])
        self.assertNotIn(location['site'], str(self.catalog.listing()))
        self.as_user(self.member)
        catalog = AzureCatalog(self, self.originals, self.auth, groups=self.catalog.groups, pipeline='cloud-test',
                               connectors=ExternalSources(self.auth, {}, trust=trust), scan_topic=self.topic)
        self.assertEqual(catalog.listing()['providers']['onedrive']['audiences'], ['personal'])
        draft = catalog.authorize(Authorization(provider='onedrive', authorize_sample=False))
        key = draft['id']
        self.assertEqual(draft['locations'], {'recovery':'Recovery notes'})
        before_check = deepcopy(self.state)
        metadata = dict(id='file', path='recovery/protected.csv', size=40, etag='v1')
        with patch.object(ExternalSources, 'drive_items', return_value=[metadata]) as provider:
            for user, name, revision in [(self.admin, 'recovery', 1), (self.other, 'recovery', 1),
                                         (self.member, 'unregistered', 1), (self.member, 'recovery', 2)]:
                self.as_user(user)
                with self.assertRaises(HTTPException):
                    catalog.check_location(key, revision, name)
            provider.assert_not_called()
            self.assertEqual(catalog.check_location(key, 1, 'recovery'), dict(files=1, size=40))
            self.assertIs(provider.call_args.args[2], False)
            self.assertEqual(self.state, before_check)
            self.assertFalse(self.copies or self.queue)
            provider.side_effect = ingestion.IngestionError('incomplete_source')
            with self.assertRaises(HTTPException) as blocked:
                catalog.check_location(key, 1, 'recovery')
            self.assertEqual(blocked.exception.status_code, 422)

            def changed(*args, authorize=None):
                self.assertIsNone(authorize)
                self.state['locations']['recovery']['approval'] = 'changed-approval'
                return [metadata]

            provider.side_effect = changed
            with self.assertRaises(HTTPException) as outdated:
                catalog.check_location(key, 1, 'recovery')
            self.assertEqual(outdated.exception.status_code, 409)
        catalog.save(key, SourceEdit(revision=1, name='Runbook', scope='recovery', audience='personal', refresh='manual'))
        catalog.change(key, 'submit', SourceCommand(revision=2, reviewed=True))
        with self.assertRaises(HTTPException):
            catalog.check_location(key, 3, 'recovery')
        data = b'Policy,Days\nDaily,31\n'
        item = dict(id='file', path='recovery/log.csv', size=len(data), etag='v1')
        def files(location, user, download, expected=None, *, authorize=None):
            if download:
                authorize()
            return [dict(item, data=data) if download else item.copy()]
        with patch.object(ExternalSources, 'drive_items', side_effect=files):
            snapshot = catalog.sync_manifest(key, 3)['snapshot']
            with self.assertRaises(HTTPException) as stale:
                catalog.change(key, 'sync', SourceCommand(revision=3, reviewed=True, snapshot=snapshot))
            self.assertEqual(stale.exception.status_code, 503)
            self.assertFalse(self.copies)
            self.as_user(self.admin)
            self.assertEqual(catalog.processing_status()['scan_check']['status'], 'configuration_changed')
            self.confirm_delivery(catalog)
            self.as_user(self.member)
            with patch.object(catalog.originals, 'commit', side_effect=HTTPException(409)), self.assertRaises(HTTPException):
                catalog.change(key, 'sync', SourceCommand(revision=3, reviewed=True, snapshot=snapshot))
            self.assertFalse(self.copies or self.state['staging'])
            catalog.change(key, 'sync', SourceCommand(revision=3, reviewed=True, snapshot=snapshot))
        self.assertTrue(self.copies)
        self.assertFalse(self.state['staging'])
        self.as_user(self.admin)
        with self.assertRaises(HTTPException):
            self.catalog.revoke_location('recovery', SourceCommand(revision=1, reviewed=True, snapshot=before['snapshot']))
        impact = self.catalog.location_registry()['locations'][0]
        self.assertEqual(impact['sources'], 1)
        self.catalog.revoke_location('recovery', SourceCommand(revision=1, reviewed=True, snapshot=impact['snapshot']))
        self.assertNotIn(key, self.state['sources'])
        self.assertFalse(self.catalog.location_registry()['locations'])
        self.assertEqual(len(self.state['retired']), 1)
        library, _ = self.pipeline()
        await library.maintain()
        self.assertFalse(self.copies)

    async def test_delegated_sharepoint_turn_and_revocation(self):
        import httpx
        from fde import dialogue, enterprise, external
        from fde.identity import EnterpriseEntra, current_user
        from fde.onboarding import Authorization, SourceCommand, SourceEdit

        auth = EnterpriseEntra(self.auth.tenant, self.auth.audience, str(uuid4()), 'api.example',
                               admin=self.admin.owner.split(':')[-1], admin_type='User')
        auth.verify = Mock(return_value=self.member)
        site = dict(site_url='https://example.sharepoint.com/sites/Platform', web=str(uuid4()), name='Architecture')
        location = external.DriveLocation(provider='sharepoint', permission='Sites.Selected', site=str(uuid4()),
            drive='drive', folder='approved', parent='parent', approval='test-approval', title='Design library', name='docs',
            download_host='example.sharepoint.com', publisher=self.manager.owner.split(':')[-1], synthetic=True,
            conditional_access_reviewed=True, uniform_access=True, unlabelled=True, library=site)
        data = b'Class,Days\nPlan,31\n'
        ids = dict(tenantId=auth.tenant, siteId=location.site, siteUrl=site['site_url'], webId=site['web'], listId=str(uuid4()))
        drive = dict(id='drive', driveType='documentLibrary', name=site['name'])
        folder = dict(id='approved', folder=dict(childCount=1), parentReference=dict(id='parent', driveId='drive'), sharepointIds=ids)
        file = dict(id='file', name='test.csv', size=len(data), file={}, sharepointIds=ids,
                    parentReference=dict(id='approved', driveId='drive'), eTag='"v1"')
        session_keys = []
        requests = []
        revoked = False

        def transport(request):
            session_keys.append(set(external.SESSION.get()))
            requests.append(request.url.path)
            self.assertEqual(request.method, 'GET')
            if request.url.host == location.download_host:
                self.assertEqual(request.url.path, '/approved-once')
                self.assertNotIn('Authorization', request.headers)
                return httpx.Response(200, content=data)
            self.assertEqual(request.url.host, 'graph.microsoft.com')
            self.assertEqual(request.headers['Authorization'], 'Bearer derived-test-only')
            if request.url.path == '/v1.0/drives/drive':
                return httpx.Response(200, json=drive)
            if request.url.path == '/v1.0/drives/drive/items/approved':
                return httpx.Response(200, json=folder)
            if request.url.path == '/v1.0/drives/drive/items/approved/children':
                return httpx.Response(200, json=dict(value=[file]))
            self.assertEqual(request.url.path, '/v1.0/drives/drive/items/file/content')
            self.assertEqual(request.headers['If-Match'], file['eTag'])
            if revoked:
                return httpx.Response(403)
            return httpx.Response(302, headers={'location':f'https://{location.download_host}/approved-once'})

        async def generate(instructions, context, schema):
            self.assertIsNone(external.SESSION.get())
            self.assertIsNone(current_user.get())
            return schema(claims=[dialogue.Claim(text='31 days', citation=1, quote='31')]), 8

        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(transport)))
        sources = external.ExternalSources(auth, {'docs':location}, client=client)
        self.catalog.connectors = sources
        library, worker = self.pipeline()
        exchange = self.enterContext(patch('fde.external.OnBehalfOfCredential'))
        exchange.return_value.__enter__.return_value.get_token.return_value = SimpleNamespace(
            token='derived-test-only', expires_on=time.time()+300)
        self.as_user(self.manager)
        key = self.catalog.authorize(Authorization(provider='sharepoint', authorize_sample=False))['id']
        edit = SourceEdit(revision=1, name='Docs', scope='docs', audience='group', group_id='platform', refresh='manual')
        saved = self.catalog.save(key, edit)
        self.assertEqual(saved['target']['folder'], 'approved')
        self.catalog.change(key, 'submit', SourceCommand(revision=2, reviewed=True))
        self.as_user(self.admin)
        approval, = self.catalog.listing()['approvals']
        self.assertEqual(approval['target'], saved['target'])
        self.assertEqual(approval['target']['site'], location.site)
        self.assertEqual(approval['target']['library'], site)
        self.assertEqual(approval['group_object_id'], self.group)
        with patch.dict(sources.approved, docs=location.model_copy(update=dict(folder='other'))):
            stale, = self.catalog.listing()['approvals']
            self.assertNotIn('target', stale)
            self.assertEqual(stale['actions'], ('return',))
            self.assertEqual(stale['locations'], {'docs':'Unavailable'})
        self.assertFalse(requests)
        self.catalog.change(key, 'approve', SourceCommand(revision=3, reviewed=True))
        self.as_user(self.manager)
        with sources.bind('publisher-test-only'):
            review = self.catalog.sync_manifest(key, 4)
            self.assertNotIn('/approved-once', requests)
            self.catalog.change(key, 'sync', SourceCommand(revision=4, reviewed=True, snapshot=review['snapshot']))
            self.scan(key)
            await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        await worker.process(self.queue[0])
        await library.maintain()
        self.assertIsNone(external.SESSION.get())
        model = AsyncMock()
        model.generate.side_effect = generate
        chat = dialogue.Dialogue(library, model=model, learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        headers = {'Authorization': 'Bearer browser-test-only', 'X-FDE': 'workspace'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example', headers=headers) as client:
            source, = (await client.get('/api/chat')).raise_for_status().json()['libraries']
            self.assertNotIn('target', source)
            self.assertNotIn(location.site, str(source))
            pins = {key:source['revision']}
            (await client.put('/api/chat/collections', json=dict(name='Docs', sources=pins))).raise_for_status()
            ask = dict(question='@'+source['tag']+' How many days?', sources=pins)
            turn = (await client.post('/api/chat/turns', json=ask)).raise_for_status().json()['id']
            await chat.turns[turn].task
            result = (await client.get('/api/chat/turns/'+turn)).raise_for_status().json()
            self.assertEqual(result['claims'][0]['quote'], '31')
            self.assertIn({'owner', 'graph'}, session_keys)
            for value in ('publisher-test-only', 'browser-test-only', 'derived-test-only', 'approved-once'):
                self.assertNotIn(value, str((self.state, self.queue, result, model.generate.await_args)))
            self.assertNotIn(site['site_url'], str((result, model.generate.await_args)))
            with patch.dict(ids, webId=str(uuid4())):
                self.assertFalse((await client.get('/api/chat')).json()['libraries'])
            revoked = True
            self.assertEqual((await client.get('/api/chat/turns/'+turn)).status_code, 404)
            self.assertFalse((await client.get('/api/chat')).json()['collections'])
            original = f"/api/knowledge/sources/{key}/original/0?revision={source['revision']}"
            self.assertEqual((await client.get(original)).status_code, 404)
            self.assertEqual((await client.post('/api/chat/turns', json=ask)).status_code, 404)
            model.generate.assert_awaited_once()
            auth.verify.return_value = self.manager
            hidden, = (await client.get('/api/knowledge')).raise_for_status().json()['sources']
            self.assertNotIn('files', hidden)
            self.assertNotIn('target', hidden)
            self.assertFalse(hidden['searchable'])
            self.assertIn('disconnect', hidden['actions'])
            self.assertEqual(requests.count('/approved-once'), 1)

    def test_remote_transfer_stops_between_file_operations_when_delivery_changes(self):
        import httpx
        from fastapi import HTTPException
        from fde import external
        from fde.onboarding import Authorization, SourceCommand, SourceEdit

        owner = self.member.owner.split(':')[-1]
        host = 'example-my.sharepoint.com'
        location = external.DriveLocation(provider='onedrive', permission='Files.SelectedOperations.Selected', site=str(uuid4()),
                    drive='drive', folder='selected', parent='parent', approval='test-only', title='Files', name='docs',
                    download_host=host, publisher=owner, synthetic=True, conditional_access_reviewed=True,
                    uniform_access=True, unlabelled=True)
        data = b'Class,Days\nTest,30\n'
        ids = dict(siteId=location.site, tenantId=self.auth.tenant)
        files = [dict(id=name, name=name+'.csv', file={}, eTag='"1"', size=len(data), sharepointIds=ids,
                      parentReference=dict(driveId='drive', id='selected')) for name in ('first','second')]
        downloads, writes = [], []
        store = self.originals.store
        self.addCleanup(external.SESSION.reset, external.SESSION.set(dict(owner=self.member.owner,
                        graph=SimpleNamespace(token='derived', expires_on=time.time()+90))))

        def withdraw():
            self.catalog.record_event(json.dumps(self.scan_check_event(scanResultType='Error')), self.topic)

        def transport(request):
            path = request.url.path
            if request.url.host == host:
                downloads.append(path)
                if len(downloads) == 1 and phase == 'download':
                    withdraw()
                if len(downloads) == 1 and phase == 'replaced':
                    self.as_user(self.admin)
                    self.confirm_delivery(self.catalog)
                    self.as_user(self.member)
                return httpx.Response(200, content=data)
            self.assertEqual(request.url.host, 'graph.microsoft.com')
            if path.endswith('/drives/drive'):
                return httpx.Response(200, json=dict(id='drive', driveType='business', owner=dict(user=dict(id=owner))))
            if path.endswith('/selected'):
                return httpx.Response(200, json=dict(id='selected', folder=dict(childCount=2), sharepointIds=ids,
                                                    parentReference=dict(driveId='drive', id='parent')))
            if path.endswith('/children'):
                return httpx.Response(200, json=dict(value=files))
            self.assertTrue(path.endswith('/content'))
            return httpx.Response(302, headers={'location':'https://'+host+'/'+path.split('/')[-2]})

        def stage(source, version, body, **options):
            ref = store(source, version, body, **options)
            if source == key:
                writes.append(options['position'])
                if len(writes) == 1 and phase == 'write':
                    withdraw()
            return ref

        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(transport)))
        self.catalog.connectors = external.ExternalSources(self.auth, {'docs':location}, client=client)
        key = self.catalog.authorize(Authorization(provider='onedrive', authorize_sample=False))['id']
        self.catalog.save(key, SourceEdit(revision=1, name='Files', scope='docs', audience='personal', refresh='manual'))
        self.catalog.change(key, 'submit', SourceCommand(revision=2, reviewed=True))
        review = self.catalog.sync_manifest(key, 3)
        command = SourceCommand(revision=3, reviewed=True, snapshot=review['snapshot'])
        before = deepcopy(self.state)
        for phase in ('download', 'replaced', 'write'):
            self.state = deepcopy(before)
            downloads.clear()
            writes.clear()
            with patch.object(self.originals, 'store', side_effect=stage), self.assertRaises(HTTPException) as denied:
                self.catalog.sync(key, command)
            self.assertEqual(denied.exception.status_code, 503)
            self.assertEqual(downloads, ['/first','/second'] if phase == 'write' else ['/first'])
            self.assertEqual(writes, [0] if phase == 'write' else [])
            self.assertFalse(self.copies or self.state['staging'] or self.queue)
            self.assertEqual(self.state['sources'][key], before['sources'][key])

    async def test_personal_drive_consent_restore_move_and_last_file_withdrawal(self):
        import httpx
        from fastapi import HTTPException
        from fde import external
        from fde.enterprise import LocationDraft
        from fde.onboarding import SourceCommand, SourceEdit

        site = str(uuid4())
        owner = self.member.owner.split(':')[-1]
        host = 'example-my.sharepoint.com'
        directory = f'https://{host}/personal/owner'
        ids = dict(siteId=site, tenantId=self.auth.tenant, siteUrl=directory, listId=str(uuid4()), webId=str(uuid4()))
        drive = dict(id='b!personal', driveType='business', owner=dict(user=dict(id=owner)), webUrl=directory+'/Documents')
        root = dict(id='reviewed-folder', name='Plans', folder=dict(childCount=1), sharepointIds=ids,
                    parentReference=dict(driveId=drive['id'], id='original-parent'))
        data = b'Tier,Days\nBasic,28\n'
        entry = dict(id='first', name='retention.csv', file={}, size=len(data), eTag='"v1"', sharepointIds=ids,
                     parentReference=dict(driveId=drive['id'], id=root['id']))
        base = '/v1.0/drives/b!personal'
        children = dict(value=[entry])
        routes = {'/v1.0/me/drives':dict(value=[drive]), base:drive, base+'/root:/Atlas/Plans':root,
                  base+'/items/reviewed-folder':root, base+'/items/reviewed-folder/children':children}
        requests = []
        revoked = False

        def transport(request):
            requests.append(request.url.path)
            self.assertEqual(request.method, 'GET')
            if request.url.host == host:
                self.assertEqual(request.url.path, '/one-time-download')
                self.assertNotIn('Authorization', request.headers)
                return httpx.Response(200, content=data)
            self.assertEqual(request.url.host, 'graph.microsoft.com')
            self.assertEqual(request.headers['Authorization'], 'Bearer '+delegated.token)
            if revoked:
                return httpx.Response(403, json={'error':{'message':'test-only'}})
            if request.url.path == base+'/items/first/content':
                self.assertEqual(request.headers['If-Match'], entry['eTag'])
                return httpx.Response(302, headers={'location':f'https://{host}/one-time-download'})
            return httpx.Response(200, json=routes[request.url.path])

        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(transport)))
        trust = external.ConnectorTrust(onedrive_host=host)
        sources = external.ExternalSources(self.auth, {}, trust=trust, client=client)
        self.catalog.connectors = sources
        library, worker = self.pipeline()
        exchange = self.enterContext(patch('fde.external.OnBehalfOfCredential'))
        delegated = SimpleNamespace(token='first-exchange', expires_on=time.time()+90)
        exchange.return_value.__enter__.return_value.get_token.return_value = delegated
        lookup = external.DriveLookup(provider='onedrive', path='Atlas/Plans', reviewed=True)
        with sources.bind('owner-assertion'):
            resolved = self.catalog.resolve_location(lookup)
            sent = self.catalog.request_location(external.LocationRequest(lookup=lookup, title='My plans',
                                                snapshot=resolved['snapshot'], reviewed=True))
        self.assertEqual(requests.count('/v1.0/me/drives'), 2)
        self.assertFalse(any(route.endswith(('/children','/content')) for route in requests))
        self.as_user(self.admin)
        approval, = self.catalog.listing()['location_requests']
        self.assertNotIn('Atlas/Plans', str(approval))
        location = dict(approval['target'], name=sent['name'], provider='onedrive', title='My plans', publisher=owner,
                        approval='synthetic-owner', synthetic=True, conditional_access_reviewed=True, uniform_access=True, unlabelled=True)
        self.catalog.register_location(external.RegisterLocation(location=location, revision=0, reviewed=True,
                                                                 request_snapshot=approval['snapshot']))
        self.as_user(self.member)
        approved, = self.catalog.listing()['approved_locations']
        draft = LocationDraft(provider='onedrive', authorize_sample=False, snapshot=approved['snapshot'])
        key = self.catalog.authorize(draft, location=approved['name'])['id']
        edit = SourceEdit(revision=1, name='Plan', scope=approved['name'], audience='personal', refresh='manual')
        with self.assertRaises(HTTPException):
            self.catalog.save(key, edit.model_copy(update={'audience':'group','group_id':'platform'}))
        self.catalog.save(key, edit)
        self.catalog.change(key, 'submit', SourceCommand(revision=2, reviewed=True))
        with sources.bind('owner-assertion'):
            manifest = self.catalog.sync_manifest(key, 3)
            self.assertNotIn('/one-time-download', requests)
            self.catalog.sync(key, SourceCommand(revision=3, reviewed=True, snapshot=manifest['snapshot']))
            self.assertTrue(self.scan(key))
            await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        await library.maintain()
        self.assertIsNone(external.SESSION.get())
        with sources.bind('owner-assertion'):
            ready, = library.choices(self.member)
            revision = ready['revision']
            self.assertIn('28', library.preview(self.member, key, revision)['text'])
            self.catalog.remember(self.member, 'Personal', {key:revision})
            count = len(requests)
            self.assertFalse(library.choices(self.other))
            self.assertEqual(len(requests), count)
            revoked = True
            self.assertFalse(library.choices(self.member))
            with self.assertRaises(HTTPException):
                library.original(self.member, key, revision, 0)
        revoked = False
        self.assertFalse(library.choices(self.member))
        delegated = SimpleNamespace(token='fresh-exchange', expires_on=time.time()+90)
        exchange.return_value.__enter__.return_value.get_token.return_value = delegated
        with sources.bind('fresh-owner-assertion'):
            self.assertEqual(library.choices(self.member), [ready])
            with patch.dict(root['parentReference'], id='moved-parent'):
                self.assertFalse(library.choices(self.member))
                with self.assertRaises(HTTPException):
                    self.catalog.sync_manifest(key, revision)
            children['value'] = []
            root['folder']['childCount'] = 0
            self.assertFalse(library.choices(self.member))
            removal = self.catalog.sync_manifest(key, revision)
            self.assertTrue(removal['withdraw'])
            self.catalog.sync(key, SourceCommand(revision=revision, reviewed=True, snapshot=removal['snapshot']))
            self.assertFalse(self.catalog.saved(self.member))
        worker.purge_analysis()
        await library.maintain()
        self.assertFalse(self.copies or self.state['retired'] or self.queue)
        self.assertEqual(requests.count('/one-time-download'), 1)
        self.assertEqual(requests.count('/v1.0/me/drives'), 2)
        for value in ('owner-assertion', 'first-exchange', 'fresh-exchange', 'one-time-download', directory):
            self.assertNotIn(value, str(self.state))

    async def published_repository(self, files=None, *, root=False, expected_status='Ready'):
        import httpx
        from fde.enterprise import LocationDraft
        from fde.external import ConnectorTrust, ExternalSources, LocationRequest, RegisterLocation, RepositoryLookup
        from fde.onboarding import SourceCommand, SourceEdit

        publisher, reader = self.manager.owner.split(':')[-1], self.member.owner.split(':')[-1]
        readers = {publisher:11, reader:12}
        access = dict(contents='read', metadata='read')
        permissions = {11:'write', 12:'read'}
        files = files or {'Backup #1.bicep': b'param region string\nvar retentionDays = 35\n'}
        blobs = {hashlib.sha1(f'blob {len(data)}\0'.encode()+data).hexdigest(): (path, data) for path, data in files.items()}
        repository = 'example/operations'
        base = '/repos/'+repository
        branch = 'release/current' if root else 'main'
        commit, tree = 'a'*40, 'b'*40
        requests = []

        def transport(request):
            route = request.url.path
            requests.append(route)
            self.assertEqual(request.url.host, 'api.github.com')
            if route == base+'/installation':
                return httpx.Response(200, json=dict(id=123, app_id=42, account=dict(login='example'), suspended_at=None,
                                                     repository_selection='selected', permissions=access))
            if route == '/app/installations/123/access_tokens':
                self.assertEqual(request.method, 'POST')
                self.assertIn(json.loads(request.content), [dict(repositories=['operations'], permissions=access),
                                                             dict(repository_ids=[9], permissions=access)])
                return httpx.Response(201, json=dict(token='synthetic-reader-only', permissions=access,
                                      repositories=[dict(id=9, full_name=repository)], repository_selection='selected'))
            self.assertEqual(request.headers['authorization'], 'Bearer synthetic-reader-only')
            if route == '/graphql':
                variables = dict(owner='example', name='operations', ref='refs/heads/'+branch)
                target = dict(databaseId=9, ref=dict(target=dict(__typename='Commit', oid=commit)))
                if root:
                    self.assertIn('... on Commit { tree', json.loads(request.content)['query'])
                    target['ref']['target']['tree'] = dict(__typename='Tree', oid=tree)
                else:
                    variables['expression'] = commit+':infra/docs'
                    target['object'] = dict(__typename='Tree', oid=tree)
                self.assertEqual(json.loads(request.content)['variables'], variables)
                return httpx.Response(200, json=dict(data=dict(repository=target)))
            self.assertEqual(request.method, 'GET')
            for number, permission in permissions.items():
                if route == f'/user/{number}':
                    return httpx.Response(200, json=dict(login=f'member{number}', id=number))
                if route == f'{base}/collaborators/member{number}/permission':
                    return httpx.Response(200, json=dict(user=dict(id=number), permission=permission))
            if route == base:
                return httpx.Response(200, json=dict(id=9, default_branch=branch))
            if route == base+'/git/ref/heads/'+branch:
                return httpx.Response(200, json=dict(ref='refs/heads/'+branch, object=dict(type='commit', sha=commit)))
            if route == base+'/git/trees/'+tree:
                nodes = [dict(type='blob', mode='100644', path=path, sha=blob, size=len(data))
                         for blob, (path, data) in blobs.items()]
                return httpx.Response(200, json=dict(sha=tree, truncated=False, tree=nodes))
            return httpx.Response(200, content=blobs[route.removeprefix(base+'/git/blobs/')][1])

        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(transport)))
        self.enterContext(patch.dict(os.environ, FDE_GITHUB_APP_ID='42'))
        trust = ConnectorTrust(github_installation=123, github_users=readers)
        self.catalog.connectors = ExternalSources(self.auth, {}, trust=trust, client=client, github_assertion=lambda:'test-app')
        library, worker = self.pipeline()
        self.as_user(self.manager)
        lookup = (RepositoryLookup(provider='github', repository='https://github.com/'+repository+'.git', folder='/', reviewed=True)
              if root else RepositoryLookup(provider='github', repository=repository, branch='main', folder='infra/docs', reviewed=True))
        check = self.catalog.resolve_location(lookup)
        self.assertEqual(check['target']['branch'], branch)
        self.catalog.request_location(LocationRequest(lookup=lookup, title='Operations code', snapshot=check['snapshot'], reviewed=True))
        self.as_user(self.admin)
        pending, = self.catalog.listing()['location_requests']
        target = pending['target'].copy()
        self.assertEqual(target.pop('git'), dict(commit=commit, tree=tree))
        location = dict(name=pending['name'], provider='github', title=pending['title'], approval='reviewed-1',
                        publisher=publisher, readers=readers, synthetic=True, **target)
        self.catalog.register_location(RegisterLocation(revision=0, location=location, reviewed=True, request_snapshot=pending['snapshot']))
        self.assertFalse(any('/git/trees/' in route or '/git/blobs/' in route for route in requests))
        self.as_user(self.manager)
        approved, = self.catalog.listing()['approved_locations']
        draft = LocationDraft(provider='github', authorize_sample=False, snapshot=approved['snapshot'])
        key = self.catalog.authorize(draft, location=approved['name'])['id']
        self.assertEqual(self.catalog.check_location(key, 1, approved['name']),
                 dict(files=len(files), size=sum(map(len, files.values()))))
        self.catalog.save(key, SourceEdit(revision=1, name='Operations code', scope=approved['name'], audience='group',
                                          group_id='platform', refresh='manual'))
        self.catalog.change(key, 'submit', SourceCommand(revision=2, reviewed=True))
        self.as_user(self.admin)
        self.catalog.change(key, 'approve', SourceCommand(revision=3, reviewed=True))
        self.as_user(self.manager)
        manifest = self.catalog.sync_manifest(key, 4)
        self.assertEqual(manifest['commit'], commit)
        self.assertFalse(self.copies or self.queue or any('/git/blobs/' in route for route in requests))
        self.catalog.sync(key, SourceCommand(revision=4, reviewed=True, snapshot=manifest['snapshot']))
        for position in range(len(files)):
            self.assertTrue(self.scan(key, position))
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        await library.maintain()
        self.assertEqual(self.state['sources'][key]['status'], expected_status)
        self.assertEqual(self.catalog.listing()['sources'][0]['commit'], commit)
        for blob in blobs:
            self.assertEqual(requests.count(base+'/git/blobs/'+blob), 1)
        self.assertNotIn('synthetic-reader-only', str(self.state))
        self.as_user(self.member)
        return library, key, permissions, requests

    async def test_github_large_repository_keeps_one_library(self):
        from fde.external import MAX_REPO_FILES, PersonalRepository

        files = {f'docs/guide-{number:03}.md': f'Guide for sample {number}'.encode() for number in range(131)}
        library, key, _, _ = await self.published_repository(files, root=True)
        self.assertEqual(len(library.index.records), len(files))
        last = library.index.records[-1]
        self.assertEqual(last['position'], 130)
        library.index.retrieve = AsyncMock(return_value=[last['id']])
        revision = self.state['sources'][key]['revision']
        result = await library.search_knowledge(self.member, {key:revision}, 'sample 130')
        self.assertEqual(result['citations'][0]['path'], 'docs/guide-130.md')
        self.assertEqual(library.original(self.member, key, revision, 130)[1], files['docs/guide-130.md'])
        manifest = [dict(path=f'guide-{number}.md', size=12, digest='a'*64, blob='b'*40) for number in range(MAX_REPO_FILES+1)]
        data = dict(repository='example/demo', branch='main', folder='/', commit='a'*40, synthetic=True, reviewed=True)
        self.assertEqual(len(PersonalRepository(**data, files=manifest[:131]).files), 131)
        with self.assertRaises(ValueError):
            PersonalRepository(**data, files=manifest)
        with self.assertRaises(ValueError):
            PersonalRepository(**data, files=[dict(item, size=ingestion.MAX_UPLOAD_BYTES) for item in manifest[:9]])

    async def test_github_retries_only_throttled_image(self):
        from fde import indexing

        calls = []
        extract = indexing.extract

        async def limited(analyzer, scope, entry, **kwargs):
            calls.append(entry['position'])
            if entry['position'] == 1 and calls.count(1) == 1:
                raise ingestion.AnalysisThrottled({'Retry-After':'35'})
            return await extract(analyzer, scope, entry, **kwargs)

        with patch.object(indexing, 'extract', side_effect=limited), patch('fde.azure_library.asyncio.sleep') as delay:
            await self.published_repository({'first.png':PNG, 'second.png':PNG+b'2'})
        self.assertEqual(calls, [0, 1, 1])
        delay.assert_awaited_once_with(35)

    async def test_github_image_throttle_limit_reports_affected_position(self):
        from fde import indexing

        with patch.object(indexing, 'extract', side_effect=ingestion.AnalysisThrottled({})) as analysis, patch('fde.azure_library.asyncio.sleep') as delay:
            library, key, _, _ = await self.published_repository({'README.md':b'Sample', 'screen.png':PNG}, expected_status='Processing failed')
        self.assertEqual(analysis.await_count, 3)
        self.assertEqual([call.args[0] for call in delay.await_args_list], [20, 40])
        self.as_user(self.manager)
        source, = self.catalog.listing()['sources']
        self.assertEqual(source['failed_position'], 1)
        self.assertEqual(source['files'][1]['reason'], 'analysis_throttled')
        self.assertIsNone(source['files'][0]['reason'])
        self.assertFalse(source['searchable'])
        library.index.write_documents.assert_not_awaited()

    async def test_github_serializes_image_analysis(self):
        from fde import indexing

        running = peak = 0
        extract = indexing.extract

        async def measured(*args, **kwargs):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                await asyncio.sleep(0)
                return await extract(*args, **kwargs)
            finally:
                running -= 1

        with patch.object(indexing, 'extract', side_effect=measured) as analysis:
            library, _, _, _ = await self.published_repository({f'image-{number}.png': PNG+bytes([number]) for number in range(4)})
        self.assertEqual(peak, 1)
        self.assertEqual(analysis.await_count, 4)
        self.assertEqual([item['position'] for item in library.index.records], list(range(4)))

    async def test_github_mixed_repository(self):
        from fde.external import repository_file

        for name in ['main.bicepparam', 'app.csproj', 'Program.cs', 'Dockerfile', 'deploy.ps1', 'private-network.md',
                     'deployment/azuredeploy.json', 'config.toml', 'data.jsonl', 'docs/private-link.png']:
            self.assertTrue(repository_file(name), name)
        for name in ['private.key', 'private_key.json', 'private/config.json', 'secrets.yml', '.env', '.git/config',
                     'src/node_modules/app.js', 'bin/app.cs', 'src/build/foo.py', 'lib.min.js', 'test.exe']:
            self.assertFalse(repository_file(name), name)
        files = {'deploy.sh': b'echo deployment', 'private-endpoint-and-dns.bicep': b'param endpoint string',
                 'docs/network.png': PNG, 'docs/network.drawio': b'<mxGraphModel><root><mxCell id="1" value="Network"/></root></mxGraphModel>'}
        library, key, _, _ = await self.published_repository(files)
        result = await library.search_knowledge(self.member, {key:self.state['sources'][key]['revision']}, 'network')
        citations = {item['path'].split('/')[-1]:item for item in result['citations']}
        self.assertEqual(citations['network.drawio']['text'], 'Network')
        self.assertIn('Draw.io page 1', citations['network.drawio']['location'])
        self.assertTrue(citations['network.png']['url'].endswith('/docs/network.png'))
        self.assertEqual(citations['network.png']['analyzer'], 'prebuilt-documentSearch')
        self.assertTrue(citations['deploy.sh']['url'].endswith('#L1-L1'))

    def test_repository_drawio_pages_and_bounds(self):
        import base64
        import zlib
        from urllib.parse import quote
        from fde.repo_graph import diagram_pages

        model = ('<mxGraphModel><root><mxCell id="a" value="Web"/><object id="b" label="Database">'
                 '<mxCell vertex="1"/></object><mxCell edge="1" source="a" target="b" value="SQL"/></root></mxGraphModel>')
        encoded = base64.b64encode(zlib.compress(quote(model).encode(), wbits=-15)).decode()
        pages = diagram_pages(f'<mxfile><diagram>{model}</diagram><diagram>{encoded}</diagram></mxfile>'.encode())
        self.assertEqual([page['page'] for page in pages], [1, 2])
        self.assertEqual(pages[0]['text'], pages[1]['text'])
        self.assertIn('Web -> Database: SQL', pages[0]['text'])
        bomb = base64.b64encode(zlib.compress(b'x'*5000000, wbits=-15))
        for data in (b'<!DOCTYPE bad><mxfile/>', b'<mxfile><diagram>'+bomb+b'</diagram></mxfile>', b'not XML'):
            with self.assertRaises(ingestion.IngestionError):
                diagram_pages(data)

    async def test_signed_personal_github_import(self):
        import httpx
        from fde import dialogue, enterprise

        auth, headers = self.signed_workspace()
        reader = headers(self.member, auth.USER)
        library, _ = self.pipeline()
        chat = dialogue.Dialogue(library, model=AsyncMock(), learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        app = enterprise.workspace_routes(auth, library, chat, None, azure=True)
        content = b'def example(): return 1\n'
        item = dict(path='app.py', size=len(content), digest=hashlib.sha256(content).hexdigest(),
                    blob=hashlib.sha1(f'blob {len(content)}\0'.encode()+content).hexdigest())
        files = [item]+[dict(item, path=f'docs/sample-{index}.md') for index in range(129)]
        data = dict(repository='sample/app', branch='main', folder='/', commit='b'*40, files=files, reviewed=True, synthetic=True)
        endpoint = '/api/knowledge/github/snapshots'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example',
                                     headers={'X-FDE':'workspace'}) as client:
            home = await client.get('/')
            self.assertIn("connect-src 'self' https://raw.githubusercontent.com https://api.github.com https://login.microsoftonline.com", home.headers['content-security-policy'])
            self.assertEqual((await client.post(endpoint, json=data)).status_code, 401)
            self.state['policy']['personal_sources'] = True
            self.assertEqual((await client.post(endpoint, headers=reader, json=dict(data, token='not-accepted'))).status_code, 422)
            source = (await client.post(endpoint, headers=reader, json=data)).raise_for_status().json()
            self.assertEqual(len(source['files']), 130)
            upload = f"/api/knowledge/sources/{source['id']}/files/0?revision={source['revision']}"
            binary = {'Content-Type':'application/octet-stream'}
            other = headers(self.other, auth.USER)
            self.assertNotEqual((await client.put(upload, headers={**other, **binary}, content=content)).status_code, 200)
            self.assertFalse(self.copies)
            uploaded = (await client.put(upload, headers={**reader, **binary}, content=content)).raise_for_status().json()
        self.assertEqual(uploaded['status'], 'Awaiting upload')
        self.assertEqual(uploaded['files'][0]['state'], 'Quarantined')

    async def test_personal_github_snapshot_without_installation(self):
        from fastapi import HTTPException
        from fde.external import PersonalRepository
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        self.as_user(self.member)
        self.catalog.connectors = None
        contents = {'api.py': b'from storage import persist\n\ndef save():\n    return persist()\n',
                    'storage.py': b'def persist():\n    return 42\n'}
        files = [dict(path=name, size=len(data), digest=hashlib.sha256(data).hexdigest(),
                      blob=hashlib.sha1(f'blob {len(data)}\0'.encode()+data).hexdigest()) for name, data in contents.items()]
        data = dict(repository='example/demo', branch='main', folder='/', commit='a'*40,
                    reviewed=True, synthetic=True, files=files)
        request = PersonalRepository(**data)
        for change in (dict(audience='group'), dict(folder='other'), dict(files=[dict(files[0], path='../app.py')]),
                       dict(files=[dict(files[0], path='secrets.py')]), dict(files=files*2), dict(reviewed=False)):
            with self.assertRaises(ValueError):
                PersonalRepository(**{**data, **change})
        self.state['policy']['personal_sources'] = False
        with self.assertRaises(HTTPException):
            self.catalog.import_repository(request)
        self.state['policy']['personal_sources'] = True
        source = self.catalog.import_repository(request)
        key = source['id']
        self.assertEqual(source['audience'], 'personal')
        with self.assertRaises(HTTPException):
            self.catalog.change(key, 'revise', SourceCommand(revision=source['revision']))
        for position, content in enumerate(contents.values()):
            self.assertEqual(self.catalog.upload_size(key, source['revision'], position), len(content))
            source = self.catalog.quarantine(key, source['revision'], position, content)
        for position in range(len(files)):
            self.assertTrue(self.scan(key, position))
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        await library.maintain()
        ready, = self.catalog.listing()['sources']
        self.assertTrue(ready['searchable'])
        self.assertEqual(ready['commit'], request.commit)
        library.index.retrieve = AsyncMock(return_value=[library.index.records[0]['id']])
        result = await library.search_knowledge(self.member, {key:ready['revision']}, 'What does save return?')
        self.assertEqual(result['citations'][1]['retrieval'], 'graphify')
        self.assertEqual(result['citations'][1]['path'], 'storage.py')
        self.assertFalse(library.choices(self.other))
        self.state['policy']['personal_sources'] = False
        self.assertFalse(library.choices(self.member))

    async def test_github_root_accepts_url_and_pins_default_branch(self):
        from fde.external import RepositoryLookup

        for invalid in ('https://other.example/org/repo', 'https://github.com/org/repo/tree/main',
                        'https://github.com/org/repo?extra', 'https://github.com/org/repo#readme'):
            with self.assertRaises(ValueError):
                RepositoryLookup(provider='github', repository=invalid, folder='/', reviewed=True)
        with self.assertRaises(ValueError):
            RepositoryLookup(provider='github', repository='org/app', folder='', reviewed=True)
        library, key, _, _ = await self.published_repository({'README.md':b'Usage notes', 'src/app.py':b'def run(): return 5'}, root=True)
        result = await library.search_knowledge(self.member, {key:self.state['sources'][key]['revision']}, 'run')
        self.assertEqual({item['url'] for item in result['citations']},
                         {'https://github.com/example/operations/blob/'+'a'*40+'/'+path+'#L1-L1' for path in ('README.md', 'src/app.py')})

    async def test_graphs_are_built_after_publication_and_routed_per_question(self):
        from fde.graphs import GraphWriter
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        blobs = {}
        container = SimpleNamespace(upload_blob=lambda name, data, overwrite: blobs.update({name:data}),
                                    list_blob_names=lambda name_starts_with: [name for name in blobs if name.startswith(name_starts_with)],
                                    delete_blob=blobs.pop)
        worker.graphs, worker.entity = GraphWriter(worker.index, container), True
        worker.graphs.topics = AsyncMock(return_value=3)
        library.managed = managed = AsyncMock(enabled=True)
        managed.link.return_value = True
        managed.finish_entity.side_effect = [None, 'graph-index']
        library.router = AsyncMock(return_value=('entity', ['Backups']))
        data = pdf()
        key, revision = self.draft([('Files/test.pdf', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        self.assertEqual(self.state['sources'][key]['graphs'], dict(topics=3, texts=1))
        await library.maintain()
        row = self.state['sources'][key]
        self.assertEqual((row['status'], row['graphs']['topic'], row['graphs']['entity']), ('Ready', True, 'building'))
        scope = self.catalog.scope(row)
        record, = library.index.records
        self.assertEqual(blobs, {f"{scope.name}/{record['id']}.txt":record['content'].encode()})
        selection = {key:row['revision']}

        result = await library.search_knowledge(self.member, selection, 'Who owns backups?')
        self.assertEqual(library.router.await_args.args[1], ['agentic', 'hybrid', 'keyword', 'topic'])
        self.assertEqual(result['methods'], {key:['agentic']})
        library.entity_checks.clear()
        await library.maintain()
        self.assertEqual(self.state['sources'][key]['graphs']['entity'], 'graph-index')
        self.assertEqual(self.state['sources'][key]['revision'], row['revision'])
        self.assertEqual(self.catalog.listing()['sources'][0]['search']['graphs'], dict(topic=True, entity='ready'))

        managed.entities.return_value = [record['id']]
        result = await library.search_knowledge(self.member, selection, 'Who owns backups?')
        self.assertEqual((result['methods'], len(result['citations'])), ({key:['entity']}, 1))
        managed.entities.side_effect = ingestion.IngestionError('unverified_graph_reference')
        with self.assertLogs('fde.publication', 'WARNING') as logs:
            result = await library.search_knowledge(self.member, selection, 'Who owns backups?')
        self.assertIn('reason=unverified_graph_reference', logs.output[-1])
        self.assertEqual((result['methods'], result['failed']), ({key:['agentic']}, []))
        library.router.return_value = ('keyword', [])
        library.index.search.side_effect = None
        library.index.search.return_value = [record['id']]
        self.assertEqual((await library.search_knowledge(self.member, selection, 'ERR-43'))['methods'], {key:['keyword']})
        library.index.search.return_value = []
        self.assertEqual((await library.search_knowledge(self.member, selection, 'ERR-43'))['methods'], {key:['agentic']})
        library.index.search.return_value = ['foreign']
        self.assertTrue((await library.search_knowledge(self.member, selection, 'ERR-43'))['failed'])
        library.router.side_effect = RuntimeError('synthetic routing failure')
        self.assertEqual((await library.search_knowledge(self.member, selection, 'Backups?'))['methods'], {key:['agentic']})

        self.catalog.change(key, 'disconnect', SourceCommand(revision=row['revision']))
        worker.purge_analysis()
        self.assertFalse(blobs)
        await library.maintain()
        managed.retire_entity.assert_awaited_once_with(scope)
        managed.retire_topics.assert_awaited_once_with(scope)
        self.assertFalse(self.state['retired'])

    async def test_graph_failures_never_block_a_library(self):
        from fde.graphs import GraphWriter
        from fde.onboarding import SourceCommand

        library, worker = self.pipeline()
        worker.graphs = GraphWriter(worker.index, None)
        worker.graphs.topics = AsyncMock(side_effect=RuntimeError('synthetic'))
        library.managed = AsyncMock(enabled=False)
        library.managed.prepare.side_effect = ingestion.IngestionError('search_unavailable')
        data = pdf()
        key, revision = self.draft([('Files/test.pdf', data)])
        self.catalog.quarantine(key, revision, 0, data)
        self.scan(key)
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        await worker.process(self.queue.pop())
        await library.maintain()
        row = self.state['sources'][key]
        self.assertEqual((row['status'], row['graphs']['topic'], row['graphs']['entity']), ('Ready', False, None))
        self.assertEqual(library.search_methods(self.member, {key:row['revision']}), {key:['keyword', 'hybrid', 'agentic']})

    async def test_graphify_expands_github_chat_with_authorized_original_lines(self):
        from fastapi import HTTPException
        from fde import dialogue

        files = {'api.py': b'from storage import persist\n\ndef save():\n    return persist()\n',
                 'storage.py': b'def persist():\n    return 42\n'}
        library, key, permissions, _ = await self.published_repository(files)
        caller, definition = library.index.records
        library.index.retrieve = AsyncMock(return_value=[caller['id']])
        model = AsyncMock()
        model.generate.return_value = dialogue.GroundedAnswer(claims=[
            dialogue.Claim(text='The storage function returns 42.', citation=2, quote='return 42')]), 5
        chat = dialogue.Dialogue(library, model=model, learn=AsyncMock(), collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        selection = {key:self.state['sources'][key]['revision']}
        question = dialogue.Ask(question='What does save return through persist?', sources=selection)
        turn = (await chat.submit(self.member, question))['id']
        await chat.turns[turn].task
        answer = await chat.read(self.member, turn)
        self.assertEqual(answer['cited'], [key])
        citation = next(item for item in answer['citations'] if item['path'].endswith('storage.py'))
        self.assertEqual(citation['retrieval'], 'graphify')
        self.assertEqual(citation['url'], 'https://github.com/example/operations/blob/'+'a'*40+'/infra/docs/storage.py#L1-L2')
        self.assertIn('return 42', model.generate.await_args.args[1])
        self.assertNotIn('github.com', model.generate.await_args.args[1])
        self.assertNotIn('graphify', str(library.index.records))
        library.index.retrieve.return_value = [definition['id']]
        reverse = await library.search_knowledge(self.member, selection, 'Who calls persist?')
        self.assertEqual(reverse['citations'][1]['text'], caller['content'])
        permissions[12] = 'none'
        with self.assertRaises(HTTPException):
            await chat.read(self.member, turn)
        with self.assertRaises(HTTPException):
            await library.search_knowledge(self.member, selection, 'Who calls persist?')
        self.assertEqual(library.index.retrieve.await_count, 2)

    async def test_graphify_unavailable_preserves_original_repository_search(self):
        from fde import repo_graph

        with patch.object(repo_graph, 'extract', side_effect=TimeoutError) as extract:
            library, key, _, _ = await self.published_repository({'app.py': b'def region():\n    return "east"\n',
                                                                'main.bicep': b'param region string\n'})
        extract.assert_called_once_with({'infra/docs/app.py': 'def region():\n    return "east"\n'})
        result = await library.search_knowledge(self.member, {key:self.state['sources'][key]['revision']}, 'region')
        self.assertEqual(len(result['citations']), 2)
        self.assertTrue(all('retrieval' not in item for item in result['citations']))

    def test_graphify_limits_expansion_and_rejects_foreign_passages(self):
        from fde import repo_graph

        records = set('abcdefgh')
        hits = list('abcde')
        graph = dict(links=[('INFERRED', 0, 'a', 'f'), ('EXTRACTED', 0, 'a', 'g'),
                            ('EXTRACTED', 0, 'h', 'b'), ('EXTRACTED', 1, 'a', 'g')])
        self.assertEqual(repo_graph.expand(graph, hits, records), (list('abcgh'), {'g', 'h'}))
        self.assertEqual(repo_graph.expand(graph, [], records), ([], set()))
        graph['links'].append(('EXTRACTED', 0, 'a', 'other-snapshot'))
        with self.assertRaisesRegex(ingestion.IngestionError, 'unverified_reference'):
            repo_graph.expand(graph, hits, records)
        for invalid in ('../app.py', '/app.py', '.git/app.py', 'src/../app.py', 'config.env'):
            with self.assertRaisesRegex(ValueError, 'invalid_graph_path'):
                repo_graph.extract({invalid:'pass'})

    async def test_github_approval_to_cited_answer_and_repo_permission_loss(self):
        from fastapi import HTTPException
        from fde import dialogue

        library, key, permissions, requests = await self.published_repository()
        model, learn = AsyncMock(), AsyncMock()
        claim = dialogue.Claim(text='The template declares 35 days.', citation=1, quote='var retentionDays = 35')
        model.generate.return_value = dialogue.GroundedAnswer(claims=[claim]), 5
        chat = dialogue.Dialogue(library, model=model, learn=learn, collections=self.catalog)
        self.addAsyncCleanup(chat.close)
        self.assertFalse(chat.options(self.other)['libraries'])
        choice, = chat.options(self.member)['libraries']
        revision = choice['revision']
        selection = {key:revision}
        chat.save(self.member, dialogue.Collection(name='Infrastructure', sources=selection))
        question = dialogue.Ask(question='What retention period does the template declare?', sources=selection)
        library.index.retrieve.reset_mock()
        turn = (await chat.submit(self.member, question))['id']
        await chat.turns[turn].task
        answer = await chat.read(self.member, turn)
        self.assertEqual(answer['cited'], [key])
        citation, = answer['citations']
        self.assertEqual(citation['url'], 'https://github.com/example/operations/blob/'+'a'*40+'/infra/docs/Backup%20%231.bicep#L1-L2')
        self.assertIn('declared, not deployed', citation['location'])
        self.assertNotIn('github.com', model.generate.await_args.args[1])
        self.assertNotIn('https://github.com/', str(library.index.records))
        self.assertEqual(library.original(self.member, key, revision, 0)[0], 'infra/docs/Backup #1.bicep')
        permissions[12] = 'none'
        options = chat.options(self.member)
        self.assertFalse(options['libraries'] or options['collections'])
        with self.assertRaises(HTTPException):
            await chat.read(self.member, turn)
        with self.assertRaises(HTTPException):
            library.original(self.member, key, revision, 0)
        with self.assertRaises(HTTPException):
            await chat.submit(self.member, question)
        self.assertEqual(sum('/git/blobs/' in route for route in requests), 1)
        library.index.retrieve.assert_awaited_once()
        model.generate.assert_awaited_once()
        learn.assert_not_awaited()

    def test_repository_citations_follow_each_passage_across_long_and_blank_lines(self):
        from fde.indexing import CHUNK_SIZE, Scope, documents

        commit = 'a'*40
        lines = ['x'*(CHUNK_SIZE-1), 'y'*CHUNK_SIZE, 'param region string', *(['']*27), 'output name string']
        text = '\r\n'.join(lines)+'\r\n'
        entry = dict(position=0, image_kind='document', digest=hashlib.sha256(text.encode()).hexdigest())
        records = documents(Scope('synthetic', 'unit', 1, 'group:test'), entry, dict(commit=commit, text=text))
        self.assertEqual([item['location'] for item in records],
                         [f'{commit} {span} (declared, not deployed)' for span in ('L1-L1', 'L2-L2', 'L3-L3', 'L31-L31')])
        self.assertTrue(all(0 < len(item['content']) <= CHUNK_SIZE and 'url' not in item for item in records))
        self.assertEqual(records[2]['content'].strip(), lines[2])

    async def test_sync_is_manual_and_version_scoped(self):
        from fastapi import HTTPException
        from fde.external import RepositoryLocation
        from fde.onboarding import Authorization, SourceCommand, SourceEdit

        library, worker = self.pipeline()
        registry = Mock()
        publisher = self.manager.owner.split(':')[-1]
        registry.approved = {'example':RepositoryLocation(name='example', provider='github', title='Repo', approval='approved-repo',
                             publisher=publisher, synthetic=True, readers={publisher:11, self.member.owner.split(':')[-1]:12},
                             installation=3, repository='example/app', repository_id=9, branch='main', folder='docs')}
        registry.locations.return_value = {'example': 'Approved repository'}
        registry.binding.return_value = 'approved-binding'
        body = b'param region string\nparam size int\n'
        origin = dict(path='docs/compute.bicep', id='f'*40, commit='a'*40, size=len(body))
        registry.items.side_effect = lambda row, user, download=False, expected=None, authorize=None: [dict(origin, data=body) if download else origin.copy()]
        registry.entitled.side_effect = lambda row, user: row['origin'] == [origin]
        self.catalog.connectors = registry
        self.as_user(self.manager)
        key = self.catalog.authorize(Authorization(provider='github', authorize_sample=False))['id']
        edit = SourceEdit(revision=1, name='Repo', scope='example', audience='group', group_id='platform', refresh='manual')
        self.catalog.save(key, edit)
        self.catalog.change(key, 'submit', SourceCommand(revision=2, reviewed=True))
        with self.assertRaises(HTTPException):
            self.catalog.change(key, 'sync', SourceCommand(revision=3, reviewed=True))
        with self.assertRaises(HTTPException):
            self.catalog.sync_manifest(key, 3)
        registry.items.assert_not_called()
        self.as_user(self.admin)
        self.catalog.change(key, 'approve', SourceCommand(revision=3, reviewed=True))
        self.as_user(self.manager)
        review = self.catalog.sync_manifest(key, 4)
        self.assertEqual(review['commit'], origin['commit'])
        self.assertEqual(review['changes'], dict(added=1, changed=0, removed=0))
        self.assertFalse(review['unchanged'])
        self.assertEqual(review['files'], [dict(path=origin['path'], size=len(body), state='Pending')])
        with self.assertRaises(HTTPException):
            self.catalog.change(key, 'sync', SourceCommand(revision=4, reviewed=True))
        request = SourceCommand(revision=4, reviewed=True, snapshot=review['snapshot'])
        with patch.dict(origin, commit='e'*40), self.assertRaises(HTTPException):
            self.catalog.change(key, 'sync', request)
        with patch.dict(self.state['scan_check'], status='waiting'), self.assertRaises(HTTPException) as blocked:
            self.catalog.change(key, 'sync', request)
        self.assertEqual(blocked.exception.status_code, 503)
        self.assertFalse(self.copies)
        self.assertFalse(any(call.kwargs.get('download') for call in registry.items.call_args_list))
        result = self.catalog.change(key, 'sync', request)
        self.assertEqual(result['status'], 'Quarantined')
        self.scan(key)
        await library.publish(key, SourceCommand(revision=self.state['sources'][key]['revision'], reviewed=True))
        await worker.process(self.queue[0])
        await library.maintain()
        ready, = library.choices(self.member)
        evidence = library.preview(self.member, key, ready['revision'])
        self.assertIn(origin['commit']+' L1-L2', evidence['location'])
        self.assertEqual(evidence['kind'], 'declaration')
        self.assertEqual(evidence['url'], 'https://github.com/example/app/blob/'+'a'*40+'/docs/compute.bicep#L1-L2')
        self.assertTrue(all('url' not in item for item in library.index.records))
        self.catalog.remember(self.member, 'Shared', {key: ready['revision']})
        before = json.dumps(self.state, sort_keys=True)
        registry.items.reset_mock()
        with patch.dict(self.ready, online=False):
            same = self.catalog.sync_manifest(key, ready['revision'])
            self.assertTrue(same['unchanged'])
            self.assertEqual(same['changes'], dict(added=0, changed=0, removed=0))
            request = SourceCommand(revision=ready['revision'], reviewed=True, snapshot=same['snapshot'])
            self.assertTrue(self.catalog.change(key, 'sync', request)['unchanged'])
        self.assertEqual(json.dumps(self.state, sort_keys=True), before)
        self.assertFalse(any(call.kwargs.get('download') for call in registry.items.call_args_list))
        origin['commit'] = 'b'*40
        self.assertFalse(library.choices(self.member))
        stale, = self.catalog.listing()['sources']
        self.assertEqual(stale['status'], 'Refresh required')
        self.assertNotIn('compute.bicep', str(stale))
        self.assertIn('sync', stale['actions'])
        review = self.catalog.sync_manifest(key, ready['revision'])
        self.assertFalse(review['unchanged'])
        self.assertEqual(review['changes'], dict(added=0, changed=1, removed=0))
        with self.assertRaises(HTTPException):
            self.catalog.change(key, 'sync', request)
        self.catalog.change(key, 'sync', SourceCommand(revision=ready['revision'], reviewed=True, snapshot=review['snapshot']))
        self.assertFalse(self.catalog.saved(self.member))
        self.assertEqual(len(self.state['retired']), 1)
        with self.assertRaises(HTTPException):
            library.preview(self.member, key, ready['revision'])
        registry.items.side_effect = None
        registry.items.return_value = []
        revision = self.state['sources'][key]['revision']
        empty = self.catalog.sync_manifest(key, revision)
        self.assertTrue(empty['withdraw'])
        self.assertEqual(empty['changes'], dict(added=0, changed=0, removed=1))
        self.assertNotIn('compute.bicep', str(empty))
        with patch.dict(self.ready, online=False):
            result = self.catalog.change(key, 'sync', SourceCommand(revision=revision, snapshot=empty['snapshot'], reviewed=True))
        self.assertEqual(result['status'], 'Configuring')
        self.assertFalse(result['searchable'])
        self.assertEqual(len(self.state['retired']), 2)
        self.assertFalse(self.catalog.sync_manifest(key, result['revision'])['withdraw'])


class ExternalSourceContract(unittest.TestCase):
    def setUp(self):
        from fde.identity import User

        self.auth = SimpleNamespace(tenant=str(uuid4()), audience=str(uuid4()))
        self.publisher = str(uuid4())
        self.user = User(f'{self.auth.tenant}:{self.auth.audience}:{self.publisher}', frozenset({'FDE.User'}), int(time.time()+3600))
        self.config = dict(approval='test-approval', publisher=self.publisher, name='docs', title='Docs', synthetic=True)

    def test_sharepoint_library_picker_only_lists_one_checked_site(self):
        import httpx
        from fde.external import ConnectorTrust, DriveLocation, DriveLookup, ExternalSources, SESSION, SiteLookup

        host = 'example.sharepoint.com'
        url = f'https://{host}/sites/Platform'
        collection, web = str(uuid4()), str(uuid4())
        site = dict(id=f'{host},{collection},{web}', webUrl=url, isPersonalSite=False)
        ids = dict(siteId=collection, webId=web, siteUrl=url, tenantId=self.auth.tenant)
        library = dict(id='b!documents', name='Documents', driveType='documentLibrary', webUrl=url+'/Shared%20Documents',
                       sharepointIds=ids, owner={'user':{'id':'not-for-display'}})
        page = dict(value=[library, dict(library, id='b!archive', name='Archive', webUrl=url+'/Archive')])
        item = dict(id='folder', name='Runbooks', folder={}, sharepointIds=ids,
                    parentReference=dict(driveId='b!documents', id='parent'))
        routes = {f'/v1.0/sites/{host}:/sites/Platform':site, '/v1.0/sites/'+site['id']+'/drives':page,
                  '/v1.0/drives/b!documents':library, '/v1.0/drives/b!documents/root:/Runbooks':item}
        calls = []
        session = SESSION.set(dict(owner=self.user.owner, graph=SimpleNamespace(token='delegated', expires_on=time.time()+90)))
        self.addCleanup(SESSION.reset, session)

        def handle(request):
            calls.append(request.url.path)
            self.assertEqual((request.method, request.url.host), ('GET','graph.microsoft.com'))
            self.assertEqual(request.headers['Authorization'], 'Bearer delegated')
            self.assertIn('$select', request.url.params)
            self.assertNotIn('$expand', request.url.params)
            return httpx.Response(200, json=routes[request.url.path])

        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            sources = ExternalSources(self.auth, {}, trust=ConnectorTrust(sharepoint_host=host), client=client)
            for value in (url+'/subsite', url+'?extra=true', url+'#fragment', url.replace('sites/', 'personal/'),
                          url.replace('Platform','..'), url.replace('Platform', 'other%2Fsite'), 'https://'+host+'/'):
                with self.assertRaises(ValueError):
                    SiteLookup(url=value, reviewed=True)
            for request in (SiteLookup(url=url, reviewed=False), SiteLookup(url=url.replace('example.', 'other.'), reviewed=True)):
                with self.assertRaises(ingestion.IngestionError):
                    sources.site_libraries(request, self.user)
            self.assertFalse(calls)
            lookup = SiteLookup(url=url+'/', reviewed=True)
            report = sources.site_libraries(lookup, self.user)
            self.assertEqual(calls, list(routes)[:2])
            self.assertEqual([entry['name'] for entry in report['libraries']], ['Archive','Documents'])
            self.assertNotIn('not-for-display', str(report))
            self.assertNotIn('Shared%20Documents', str(report))
            chosen = report['libraries'][1]
            details = dict(provider='sharepoint', path='Runbooks', drive=chosen['drive'], site_url=url,
                           library_snapshot=chosen['snapshot'], reviewed=True)
            for change in (dict(provider='onedrive'), dict(library_snapshot=None), dict(site_url=None)):
                with self.assertRaises(ValueError):
                    DriveLookup(**dict(details, **change))
            request = DriveLookup(**details)
            result = sources.lookup_drive(request, self.user)
            self.assertEqual(result['library'], dict(site_url=url, web=web, name='Documents'))
            self.assertEqual(calls[2:], list(routes))
            scope = DriveLocation(**self.config, **result, provider='sharepoint', permission='Sites.Selected', download_host=host,
                                  conditional_access_reviewed=True, uniform_access=True, unlabelled=True)
            routes['/v1.0/drives/b!documents/items/folder'] = item
            routes['/v1.0/drives/b!documents/items/folder/children'] = dict(value=[])
            self.assertEqual(sources.drive_items(scope, self.user, False), [])
            for record, change in [(library, dict(name='Renamed')), (ids, dict(webId=str(uuid4()))), (ids, dict(siteUrl=url+'2'))]:
                calls.clear()
                with patch.dict(record, change), self.assertRaises(ingestion.IngestionError):
                    sources.drive_items(scope, self.user, False)
                self.assertFalse(any(route.endswith('/children') for route in calls))
            for record, change in [(site, dict(webUrl=url+'2')), (site, dict(isPersonalSite=True)),
                                   (library, dict(name='Renamed')), (library, dict(driveType='business')),
                                   (library, dict(webUrl=url+'2/Docs')), (library, dict(sharepointIds=dict(ids, tenantId=str(uuid4())))),
                                   (page, dict(value=[library,library])), (page, {'@odata.nextLink':'https://elsewhere.invalid'})]:
                calls.clear()
                with patch.dict(record, change), self.assertRaises(ingestion.IngestionError):
                    sources.lookup_drive(request, self.user)
                self.assertFalse(any(route.startswith('/v1.0/drives/') for route in calls))
            with patch.dict(item, sharepointIds=dict(ids, webId=str(uuid4()))), self.assertRaises(ingestion.IngestionError):
                sources.lookup_drive(request, self.user)

    def test_personal_folder_lookup_uses_only_a_single_existing_owned_business_drive(self):
        import httpx
        from fde.external import ConnectorTrust, DriveLookup, ExternalSources, SESSION

        host = 'example-my.sharepoint.com'
        site = f'https://{host}/personal/owner'
        collection = str(uuid4())
        drive = dict(id='b!owned', driveType='business', owner=dict(user=dict(id=self.publisher)), webUrl=site+'/Documents')
        listing = dict(value=[drive])
        folder = dict(id='runbooks', name='Runbooks', folder=dict(childCount=1), parentReference=dict(id='team',driveId='b!owned'),
                      sharepointIds=dict(siteId=collection, siteUrl=site, tenantId=self.auth.tenant))
        routes = {'/v1.0/me/drives':listing, '/v1.0/drives/b!owned':drive, '/v1.0/drives/b!owned/root:/Team/Runbooks':folder}
        calls = []
        self.addCleanup(SESSION.reset, SESSION.set(dict(owner=self.user.owner, graph=SimpleNamespace(token='derived', expires_on=time.time()+90))))

        def handle(request):
            self.assertEqual((request.method, request.url.host), ('GET','graph.microsoft.com'))
            self.assertEqual(request.headers['authorization'], 'Bearer derived')
            calls.append(request.url.path)
            if request.url.path == '/v1.0/me/drives':
                self.assertEqual(dict(request.url.params), {'$select':'id,driveType,owner,webUrl', '$top':'1'})
            return httpx.Response(200, json=routes[request.url.path])

        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            sources = ExternalSources(self.auth, {}, trust=ConnectorTrust(onedrive_host=host), client=client)
            lookup = DriveLookup(provider='onedrive', path='Team/Runbooks', reviewed=True)
            with self.assertRaises(ValueError):
                DriveLookup(provider='sharepoint', path=lookup.path, reviewed=True)
            with self.assertRaises(ingestion.IngestionError):
                sources.lookup_drive(lookup.model_copy(update={'reviewed':False}), self.user)
            self.assertFalse(calls)
            expected = dict(site=collection, drive='b!owned', parent='team', folder='runbooks')
            self.assertEqual(sources.lookup_drive(lookup, self.user), expected)
            self.assertEqual(calls, list(routes))
            for target, change in [(listing, dict(value=[])), (listing, dict(value=[drive,drive])),
                                   (listing, {'@odata.nextLink':'https://example.invalid'}), (drive, dict(driveType='personal')),
                                   (drive, dict(owner={})), (drive, dict(owner=dict(user=dict(id=str(uuid4()))))),
                                   (drive, dict(webUrl='https://other.sharepoint.com/personal/owner/Documents')),
                                   (drive, dict(webUrl=f'https://{host}/sites/other/Documents'))]:
                calls.clear()
                with patch.dict(target, change), self.assertRaises(ingestion.IngestionError):
                    sources.lookup_drive(lookup, self.user)
                self.assertEqual(calls, ['/v1.0/me/drives'])
            calls.clear()
            self.assertEqual(sources.lookup_drive(lookup.model_copy(update={'drive':'b!owned'}), self.user), expected)
            self.assertEqual(calls, list(routes)[1:])

    def test_exact_drive_path_lookup_is_metadata_only(self):
        import httpx
        from fde.external import ConnectorTrust, DriveLookup, ExternalSources, SESSION

        site = str(uuid4())
        directory = dict(id='b!drive', driveType='documentLibrary', owner={'user':{'id':self.publisher}})
        ids = dict(siteId=site, tenantId=self.auth.tenant, siteUrl='https://example.sharepoint.com/sites/infra')
        item = dict(id='child', name='Recovery & Ops', folder={'childCount':14}, sharepointIds=ids,
                    parentReference={'driveId':'b!drive','id':'parent'}, webUrl='not-returned')
        calls = []
        bound = SESSION.set(dict(owner=self.user.owner, graph=SimpleNamespace(token='synthetic', expires_on=time.time()+90)))
        self.addCleanup(SESSION.reset, bound)

        def handle(request):
            self.assertEqual((request.method, request.url.host), ('GET', 'graph.microsoft.com'))
            self.assertEqual(request.headers['authorization'], 'Bearer synthetic')
            route = request.url.raw_path.split(b'?')[0]
            calls.append(route)
            if route == b'/v1.0/drives/b!drive':
                return httpx.Response(200, json=directory)
            self.assertEqual(route, b'/v1.0/drives/b!drive/root:/Team%20docs/Recovery%20%26%20Ops')
            self.assertEqual(list(request.url.params), ['$select'])
            return httpx.Response(200, json=item)

        config = dict(drive='b!drive', path='Team docs/Recovery & Ops', provider='sharepoint', reviewed=True)
        trust = ConnectorTrust(sharepoint_host='example.sharepoint.com', onedrive_host='example-my.sharepoint.com')
        preview = DriveLookup(**config)
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            sources = ExternalSources(self.auth, {}, trust=trust, client=client)
            for path in ('', '../elsewhere', '/root', 'notes//drafts', 'https://example.invalid', 'path?query', 'notes/%2F'):
                with self.assertRaises(ValueError):
                    DriveLookup(**dict(config, path=path))
            for connector, request in [(ExternalSources(self.auth, {}, client=client), preview),
                                       (sources, DriveLookup(**dict(config, reviewed=False)))]:
                with self.assertRaises(ingestion.IngestionError):
                    connector.lookup_drive(request, self.user)
            self.assertFalse(calls)
            expected = dict(site=site, drive='b!drive', folder='child', parent='parent')
            self.assertEqual(sources.lookup_drive(preview, self.user), expected)
            self.assertEqual(len(calls), 2)
            for record, change in [(item, dict(name='other')), (item, dict(remoteItem={})), (item, dict(file={})),
                                   (item, dict(sharepointIds={})), (item['parentReference'], dict(driveId='elsewhere')),
                                   (ids, dict(tenantId=str(uuid4()))), (ids, dict(siteUrl='https://untrusted.sharepoint.com/')),
                                   (ids, dict(siteUrl='https://example.sharepoint.com@elsewhere.invalid/'))]:
                with patch.dict(record, change), self.assertRaises(ingestion.IngestionError):
                    sources.lookup_drive(preview, self.user)
            private = DriveLookup(**dict(config, provider='onedrive'))
            with patch.dict(directory, driveType='business'), patch.dict(ids, siteUrl='https://example-my.sharepoint.com/personal/me'):
                self.assertEqual(sources.lookup_drive(private, self.user), expected)
                with patch.dict(directory, owner={'user':{'id':str(uuid4())}}), self.assertRaises(ingestion.IngestionError):
                    sources.lookup_drive(private, self.user)
                self.assertEqual(calls[-1], b'/v1.0/drives/b!drive')

    def test_drive_sources_require_unchanged_user_visible_items(self):
        import httpx
        from fde.external import ExternalSources, SESSION, approved_locations

        data = b'Synthetic,Days\nPlan,45\n'
        site = str(uuid4())
        parent = dict(id='parent', driveId='drive')
        site_ids = dict(siteId=site, tenantId=self.auth.tenant, siteUrl='https://example.sharepoint.com/sites/test',
                webId=str(uuid4()), listId=str(uuid4()))
        child = dict(id='file', name='capacity.csv', file={}, size=len(data), eTag='v1',
                 parentReference=dict(id='root', driveId='drive'), sharepointIds=dict(site_ids, siteId=site.upper()))
        target = 'example.sharepoint.com'
        drive = dict(id='drive', owner={'user':{'id':self.publisher}})
        content_requests = []
        session = SESSION.set(dict(owner=self.user.owner, graph=SimpleNamespace(token='delegated', expires_on=time.time()+90)))
        self.addCleanup(SESSION.reset, session)

        def handle(request):
            if request.url.host == target:
                self.assertNotIn('Authorization', request.headers)
                return httpx.Response(200, content=data)
            self.assertEqual(request.url.host, 'graph.microsoft.com')
            self.assertEqual(request.headers['Authorization'], 'Bearer delegated')
            if request.url.path.endswith('/drives/drive'):
                return httpx.Response(200, json=drive)
            if request.url.path.endswith('/root'):
                return httpx.Response(200, json=dict(id='root', folder={}, parentReference=parent, sharepointIds=site_ids))
            if request.url.path.endswith('/children'):
                return httpx.Response(200, json=dict(value=[child]))
            self.assertEqual(request.headers['If-Match'], child['eTag'])
            content_requests.append(request.url.path)
            return httpx.Response(302, headers={'Location':f'https://{target}/download'})

        for provider, permission in [('sharepoint', 'Sites.Selected'), ('onedrive', 'Files.SelectedOperations.Selected')]:
            drive['driveType'] = 'documentLibrary' if provider == 'sharepoint' else 'business'
            config = dict(self.config, provider=provider, permission=permission, drive='drive', folder='root', parent='parent',
                          site=site, download_host=target, conditional_access_reviewed=True, uniform_access=True, unlabelled=True)
            with httpx.Client(transport=httpx.MockTransport(handle)) as client:
                sources = ExternalSources(self.auth, approved_locations(json.dumps([config])), client=client)
                row = dict(scope='docs', owner=self.user.owner, provider=provider, binding=sources.binding(provider, 'docs', self.user.owner))
                item, = sources.items(row, self.user, download=True)
                self.assertEqual(item.pop('data'), data)
                row['origin'] = [item]
                self.assertTrue(sources.entitled(row, self.user))
                if provider == 'onedrive':
                    for owner in ({}, {'user':{'id':str(uuid4())}}):
                        with patch.dict(drive, owner=owner):
                            self.assertFalse(sources.entitled(row, self.user))
                for record, change in [(drive, dict(driveType='personal')), (parent, dict(id='moved')),
                                       (child, dict(eTag='v2')), (child, dict(remoteItem={}))]:
                    with patch.dict(record, change):
                        self.assertFalse(sources.entitled(row, self.user))
                content_requests.clear()
                for change in (dict(sharepointIds=None), dict(sharepointIds={}), dict(sharepointIds=dict(siteId=str(uuid4()))),
                               dict(sharepointIds=dict(siteId=site)), dict(sharepointIds=dict(site_ids, tenantId=str(uuid4()))),
                               dict(sharepointIds=dict(site_ids, webId=str(uuid4()))), dict(sharepointIds=dict(site_ids, listId=str(uuid4()))),
                               dict(sharepointIds=dict(site_ids, siteUrl='https://other.sharepoint.com/sites/test')),
                               dict(folder={}), dict(file=None), dict(eTag='*'), dict(eTag='v1\n'), dict(eTag=1)):
                    with patch.dict(child, change), self.assertRaisesRegex(ingestion.IngestionError, 'unsupported_source_item'):
                        sources.items(row, self.user, download=True)
                self.assertFalse(content_requests)
                with patch.dict(SESSION.get(), owner='not-the-reader'):
                    self.assertFalse(sources.entitled(row, self.user))
            with self.assertRaises(ValueError):
                approved_locations(json.dumps([dict(config, conditional_access_reviewed=False)]))
            with self.assertRaises(ValueError):
                approved_locations(json.dumps([dict(config, parent='root')]))

    def test_drive_access_must_survive_the_content_redirect(self):
        import httpx
        from fde.external import ExternalSources, SESSION, approved_locations

        site = str(uuid4())
        location = dict(self.config, provider='onedrive', permission='Files.SelectedOperations.Selected', drive='personal',
                        folder='folder', parent='parent', site=site, download_host='example-my.sharepoint.com',
                        conditional_access_reviewed=True, uniform_access=True, unlabelled=True)
        token = SimpleNamespace(token='synthetic', expires_on=time.time()+90)
        self.addCleanup(SESSION.reset, SESSION.set(dict(owner=self.user.owner, graph=token)))
        item = dict(id='file', name='test.csv', size=4, file={}, eTag='"etag"', sharepointIds=dict(siteId=site),
                    parentReference=dict(id='folder', driveId='personal'))
        root = dict(id='folder', folder=dict(childCount=1), sharepointIds=dict(siteId=site),
                    parentReference=dict(id='parent', driveId='personal'))
        destination = 'https://example-my.sharepoint.com/approved-download'
        requests = []

        def handle(request):
            requests.append(request.url.host)
            if request.url.host == 'example-my.sharepoint.com':
                self.assertNotIn('authorization', request.headers)
                self.assertNotIn('if-match', request.headers)
                token.expires_on = 0
                return httpx.Response(200, content=b'a,b\n')
            self.assertEqual(request.url.host, 'graph.microsoft.com')
            if request.url.path.endswith('/drives/personal'):
                return httpx.Response(200, json=dict(id='personal', driveType='business', owner=dict(user=dict(id=self.publisher))))
            if request.url.path.endswith('/folder'):
                return httpx.Response(200, json=root)
            if request.url.path.endswith('/children'):
                return httpx.Response(200, json=dict(value=[item]))
            self.assertEqual(request.headers['If-Match'], '"etag"')
            if stage == 'redirect':
                token.expires_on = 0
            return httpx.Response(302, headers=[('Location',destination)] * (2 if stage == 'ambiguous' else 1))

        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            sources = ExternalSources(self.auth, approved_locations(json.dumps([location])), client=client)
            row = dict(scope='docs', owner=self.user.owner, provider='onedrive',
                       binding=sources.binding('onedrive','docs',self.user.owner))
            for stage in ('redirect', 'ambiguous', 'download'):
                requests.clear()
                token.expires_on = time.time()+90
                with self.assertRaisesRegex(ingestion.IngestionError, 'source_access_required'):
                    sources.items(row, self.user, download=True)
                self.assertEqual(requests.count('example-my.sharepoint.com'), int(stage == 'download'))

    def test_drive_pages_stay_in_one_approved_folder_before_download(self):
        import httpx
        from fde.external import ExternalSources, GRAPH, SESSION, approved_locations

        site = str(uuid4())
        config = dict(self.config, provider='sharepoint', permission='Sites.Selected', drive='drive', folder='root',
                      parent='parent', site=site, download_host='example.sharepoint.com', conditional_access_reviewed=True,
                      uniform_access=True, unlabelled=True)
        bound = SESSION.set(dict(owner=self.user.owner, graph=SimpleNamespace(token='delegated', expires_on=time.time()+90)))
        self.addCleanup(SESSION.reset, bound)
        parent = dict(id='root', driveId='drive')
        folder = dict(childCount=2)
        endpoint = GRAPH+'/drives/drive/items/root/children'
        link = endpoint+'?$skipToken=opaque%2Bvalue%3D&$top=100'
        first = dict(id='first', name='one.csv', eTag='one', file={}, size=4, parentReference=parent, sharepointIds=dict(siteId=site))
        second = dict(first, id='second', name='two.csv', eTag='two')
        page = {'value':[first], '@odata.nextLink':link}
        last = dict(value=[second])
        requests = []

        def handle(request):
            requests.append(request.url.path)
            self.assertEqual(request.url.host, 'graph.microsoft.com')
            self.assertEqual(request.headers['Authorization'], 'Bearer delegated')
            if request.url.path.endswith('/drives/drive'):
                return httpx.Response(200, json=dict(id='drive', driveType='documentLibrary'))
            if request.url.path.endswith('/root'):
                return httpx.Response(200, json=dict(id='root', folder=folder, parentReference=dict(id='parent', driveId='drive'),
                                                    sharepointIds=dict(siteId=site)))
            if request.url.path.endswith('/content'):
                return httpx.Response(302, headers={'Location':'https://example.sharepoint.com/download'})
            if '$select' in request.url.params:
                return httpx.Response(200, json=page)
            self.assertEqual(str(request.url), link)
            return httpx.Response(200, json=last)

        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            sources = ExternalSources(self.auth, approved_locations(json.dumps([config])), client=client)
            row = dict(scope='docs', owner=self.user.owner, provider='sharepoint',
                       binding=sources.binding('sharepoint', 'docs', self.user.owner))
            row['origin'] = sources.items(row, self.user)
            self.assertEqual([item['id'] for item in row['origin']], ['first', 'second'])
            self.assertNotIn('opaque', str(row))
            self.assertTrue(sources.entitled(row, self.user))
            with patch.dict(second, eTag='changed'):
                self.assertFalse(sources.entitled(row, self.user))
            requests.clear()
            for invalid in (link.replace('graph.microsoft.com', 'unapproved.invalid'), link.replace('/root/', '/other/'),
                            link+'&$expand=children', link+'&$skiptoken=other', link+'#part', None):
                with patch.dict(page, {'@odata.nextLink':invalid}), self.assertRaises(ingestion.IngestionError):
                    sources.items(row, self.user, download=True)
            for target, changes in [(last, {'@odata.nextLink':link}), (last, dict(value=[])),
                                    (second, dict(id='first')), (folder, dict(childCount=3))]:
                with patch.dict(target, changes), self.assertRaises(ingestion.IngestionError):
                    sources.items(row, self.user, download=True)
            self.assertFalse(any(path.endswith('/content') for path in requests))

    def test_repository_lookup_verifies_reader_and_branch_without_listing_files(self):
        import httpx
        from fde.external import ConnectorTrust, ExternalSources, RepositoryLookup

        trust = ConnectorTrust(github_installation=123, github_users={self.publisher:12})
        lookup = RepositoryLookup(provider='github', repository='example/architecture', branch='release/one',
                                  folder='documents/design', reviewed=True)
        repo = '/repos/example/architecture'
        access = dict(contents='read', metadata='read')
        grant = dict(id=9, full_name='Example/Architecture')
        responses = {repo+'/installation':dict(id=123, app_id=42, account=dict(login='example'), suspended_at=None,
                                               repository_selection='selected', permissions=access),
                     '/app/installations/123/access_tokens':dict(token='mock', permissions=access, repositories=[grant]),
                     '/user/12':dict(login='reader'), repo+'/collaborators/reader/permission':dict(user={'id':12}, permission='read'),
                     repo:dict(id=9), repo+'/git/ref/heads/release/one':dict(ref='refs/heads/release/one', object=dict(type='commit', sha='a'*40))}
        folder = dict(__typename='Tree', oid='b'*40)
        reference = dict(target=dict(__typename='Commit', oid='a'*40))
        responses['/graphql'] = dict(data=dict(repository=dict(databaseId=9, object=folder, ref=reference)))
        calls = []

        def handle(request):
            calls.append(request.url.path)
            self.assertEqual(request.url.host, 'api.github.com')
            if request.url.path == '/graphql':
                self.assertEqual(request.method, 'POST')
                self.assertEqual(request.headers['authorization'], 'Bearer mock')
                payload = json.loads(request.content)
                self.assertEqual(payload['variables'], dict(owner='example', name='architecture', ref='refs/heads/release/one',
                                                            expression='a'*40+':documents/design'))
                self.assertIn('followRenames: false', payload['query'])
                self.assertIn('ref(qualifiedName: $ref)', payload['query'])
                self.assertNotRegex(payload['query'], r'entries|text|content|history|mutation')
                return httpx.Response(200, json=responses['/graphql'])
            if request.url.path.endswith('/access_tokens'):
                self.assertEqual(request.method, 'POST')
                self.assertEqual(json.loads(request.content), dict(repositories=['architecture'], permissions=access))
                return httpx.Response(201, json=responses[request.url.path])
            self.assertEqual(request.method, 'GET')
            return httpx.Response(200, json=responses[request.url.path])

        with httpx.Client(transport=httpx.MockTransport(handle)) as client, patch.dict(os.environ, FDE_GITHUB_APP_ID='42'):
            connector = ExternalSources(self.auth, {}, trust=trust, client=client, github_assertion=lambda:'app')
            with self.assertRaises(ingestion.IngestionError):
                connector.lookup_repository(lookup.model_copy(update={'reviewed':False}), self.user)
            self.assertFalse(calls)
            with patch.dict(folder, __typename='Blob'), self.assertRaises(ingestion.IngestionError):
                connector.lookup_repository(lookup, self.user)
            calls.clear()
            result = connector.lookup_repository(lookup, self.user)
            self.assertEqual(result, dict(repository=lookup.repository, repository_id=9, branch=lookup.branch,
                                          folder=lookup.folder, installation=123, git=dict(commit='a'*40, tree='b'*40)))
            self.assertEqual(calls, list(responses))
            graph = responses['/graphql']
            with patch.dict(reference['target'], oid='c'*40), self.assertRaisesRegex(ingestion.IngestionError, 'source_changed'):
                connector.lookup_repository(lookup, self.user)
            for record, change in [(graph, dict(errors=[dict(message='incomplete')])), (graph, dict(data=None)),
                                   (graph['data']['repository'], dict(object=None)), (graph['data']['repository'], dict(databaseId=10)),
                                   (folder, dict(oid='truncated')), (folder, dict(oid=None)), (folder, dict(__typename='Commit'))]:
                with patch.dict(record, change), self.assertRaisesRegex(ingestion.IngestionError, 'invalid_tree'):
                    connector.lookup_repository(lookup, self.user)
            for record, change in [(grant, dict(full_name='other/architecture')), (responses[repo], dict(id=10)),
                                   (responses[repo+'/collaborators/reader/permission'], dict(permission='none')),
                                   (responses[repo+'/git/ref/heads/release/one'], dict(ref='refs/tags/release/one'))]:
                with patch.dict(record, change), self.assertRaises(ingestion.IngestionError):
                    connector.lookup_repository(lookup, self.user)
            for change in (dict(folder='../outside'), dict(branch='main//copy'), dict(repository='org/..')):
                with self.assertRaises(ValueError):
                    RepositoryLookup(**dict(lookup.model_dump(), **change))

    def test_git_app_scope_and_revocation(self):
        import httpx
        from fde.external import ExternalSources, approved_locations
        from fde.indexing import identifier

        config = dict(self.config, provider='github', installation=123, repository='example/architecture', repository_id=9,
                      branch='main', folder='docs', readers={self.publisher: 12})
        content = b'param region string\n'
        head = dict(__typename='Commit', oid='a'*40)
        branch = dict(ref='refs/heads/main', object=dict(type='commit', sha=head['oid']))
        folder = dict(__typename='Tree', oid='c'*40)
        blob = '89830dbeaf33d155d5921143ceb33d95a07acea8'
        nodes = [dict(type='blob', mode='100644', path=name, sha=blob, size=len(content))
             for name in ('network.bicep','secrets.yaml','a.tfstate')]
        tree = dict(sha=folder['oid'], tree=nodes, truncated=False)
        permission = dict(user={'id':12}, permission='read')
        access = {'contents':'read','metadata':'read'}
        installation = dict(id=123, app_id=42, account=dict(login='Example'), repository_selection='selected',
                    permissions=access, suspended_at=None, suspended_by=None)
        issued = dict(token='test', permissions=access, repositories=[{'id':9}], repository_selection='selected')
        lookup = '/repos/example/architecture/installation'
        paths = []

        def handle(request):
            path = request.url.path
            paths.append(path)
            self.assertEqual(request.url.host, 'api.github.com')
            if path == lookup:
                self.assertEqual((request.method, request.headers['authorization']), ('GET', 'Bearer app'))
                return httpx.Response(200, json=installation)
            if path == '/app/installations/123/access_tokens':
                self.assertEqual((request.method, request.headers['authorization']), ('POST', 'Bearer app'))
                self.assertEqual(json.loads(request.content), dict(repository_ids=[9], permissions=access))
                return httpx.Response(201, json=issued)
            self.assertEqual(request.headers['authorization'], 'Bearer test')
            if path == '/user/12':
                return httpx.Response(200, json=dict(login='reader'))
            if path.endswith('/permission'):
                return httpx.Response(200, json=permission)
            if path.endswith('/architecture'):
                return httpx.Response(200, json=dict(id=9))
            if path.endswith('/git/ref/heads/main'):
                return httpx.Response(200, json=branch)
            if path == '/graphql':
                self.assertEqual(json.loads(request.content)['variables']['expression'], 'a'*40+':docs')
                return httpx.Response(200, json=dict(data=dict(repository=dict(databaseId=9, ref=dict(target=head), object=folder))))
            if path.endswith('/git/trees/'+folder['oid']):
                self.assertEqual(dict(request.url.params), {'recursive':'1'})
                return httpx.Response(200, json=tree)
            self.assertTrue(path.endswith('/git/blobs/'+blob))
            return httpx.Response(200, content=content)

        with httpx.Client(transport=httpx.MockTransport(handle)) as client, patch.dict(os.environ, FDE_GITHUB_APP_ID='42'):
            sources = ExternalSources(self.auth, approved_locations(json.dumps([config])), client=client, github_assertion=lambda:'app')
            citation = 'a'*40+' L10-L14 (declared, not deployed)'
            origin = dict(path='docs/Network #1.md', commit='a'*40)
            self.assertEqual(sources.approved['docs'].permalink(origin, citation),
                             'https://github.com/example/architecture/blob/'+'a'*40+'/docs/Network%20%231.md#L10-L14')
            for change in (dict(path='docs-extra/test.md'), dict(path='docs/../test.md'), dict(commit='f'*40)):
                with self.assertRaises(ingestion.IngestionError):
                    sources.approved['docs'].permalink(dict(origin, **change), citation)
            self.assertEqual(sources.target('docs'), dict(approval='test-approval', folder='docs', reader_count=1,
                             installation=123, repository='example/architecture', repository_id=9, branch='main'))
            row = dict(scope='docs', provider='github', owner=self.user.owner, binding=sources.binding('github','docs',self.user.owner))
            previous = {key:config[key] for key in ('name', 'title', 'publisher', 'approval', 'synthetic', 'provider',
                        'repository', 'repository_id', 'installation', 'branch', 'folder', 'readers')}
            self.assertEqual(row['binding'], identifier(self.auth.tenant, self.auth.audience, previous))
            blocked = Mock(side_effect=ingestion.IngestionError('delivery_paused'))
            with self.assertRaisesRegex(ingestion.IngestionError, 'delivery_paused'):
                sources.items(row, self.user, download=True, authorize=blocked)
            blocked.assert_called_once_with()
            self.assertFalse(any('/git/blobs/' in path for path in paths))
            paths.clear()
            item, = sources.items(row, self.user, download=True)
            self.assertEqual(item.pop('data'), content)
            self.assertEqual(item['path'], 'docs/network.bicep')
            self.assertEqual([path for path in paths if '/git/trees/' in path], ['/repos/example/architecture/git/trees/'+folder['oid']])
            row['origin'] = [item]
            self.assertTrue(sources.entitled(row, self.user))
            for change in (dict(sha='e'*40), dict(truncated=True), dict(truncated=None), dict(tree=None)):
                with patch.dict(tree, change), self.assertRaises(ingestion.IngestionError):
                    sources.items(row, self.user, download=True, expected=row['origin'])
            for invalid in [dict(id=124), dict(app_id=43), dict(account=dict(login='other')), dict(repository_selection='all'),
                            dict(permissions=dict(access, contents='write')), dict(permissions=dict(access, issues='read')),
                            dict(suspended_at='2026-01-01T00:00:00Z'), dict(suspended_by={'id':12})]:
                with patch.dict(installation, invalid):
                    before = len(paths)
                    self.assertFalse(sources.entitled(row, self.user))
                    self.assertEqual(paths[before:], [lookup])
            for invalid in [dict(repository_selection='all'), dict(permissions=dict(access, contents='write')),
                            dict(repositories=[{'id':9}, {'id':10}])]:
                with patch.dict(issued, invalid):
                    before = len(paths)
                    self.assertFalse(sources.entitled(row, self.user))
                    self.assertEqual(paths[before:], [lookup, '/app/installations/123/access_tokens'])
            for invalid in [dict(ref='refs/tags/main'), dict(ref='refs/heads/main-v2'),
                            dict(object=dict(type='tag', sha=head['oid']))]:
                with patch.dict(branch, invalid), self.assertRaisesRegex(ingestion.IngestionError, 'invalid_commit'):
                    sources.items(row, self.user, download=True, expected=row['origin'])
            with patch.dict(head, oid='f'*40):
                self.assertFalse(sources.entitled(row, self.user))
                with self.assertRaisesRegex(ingestion.IngestionError, 'source_changed'):
                    sources.items(row, self.user, download=True, expected=row['origin'])
            with patch.dict(branch['object'], sha='e'*40), self.assertRaisesRegex(ingestion.IngestionError, 'source_changed'):
                sources.items(row, self.user, download=True, expected=row['origin'])
            self.assertTrue(paths[-1].endswith('/git/ref/heads/main'))
            with patch.dict(permission, permission='none'):
                self.assertFalse(sources.entitled(row, self.user))
            self.assertEqual(sum('/git/blobs/' in path for path in paths), 1)
            content = content.replace(b'region', b'target')
            self.assertEqual(len(content), item['size'])
            with self.assertRaisesRegex(ingestion.IngestionError, 'content_mismatch'):
                sources.items(row, self.user, download=True, expected=row['origin'])


class FolderIntake(unittest.TestCase):
    def test_enterprise_pdf_checks_before_analysis(self):
        from pypdf.generic import DictionaryObject, NameObject

        for kind in ('encrypted', 'embedded', 'active'):
            writer = PdfWriter()
            writer.add_blank_page(width=400, height=500)
            if kind == 'encrypted':
                writer.encrypt('synthetic')
            elif kind == 'embedded':
                writer.add_attachment('note.txt', b'example')
            else:
                writer.root_object[NameObject('/OpenAction')] = DictionaryObject({NameObject('/S'): NameObject('/JavaScript')})
            stream = io.BytesIO()
            writer.write(stream)
            reason = 'active_pdf' if kind == 'active' else 'pdf_protected'
            with self.subTest(kind=kind), self.assertRaisesRegex(ingestion.IngestionError, reason):
                ingestion.inspect_file('.pdf', stream.getvalue())

    def test_one_bounded_folder_with_unique_relative_paths(self):
        original = ('Plans/Regions/Caf\u00e9.PDF', 1024)
        self.assertEqual(ingestion.folder_errors([original, ('Plans/Archive/Overview.docx', 200)]), [])
        for path, size, reason in [
            ('Plans/regions/Cafe\u0301.pdf', 50, 'duplicate_path'), ('Other/map.png', 50, 'invalid_folder'),
            ('Plans/.hidden/file.pdf', 1, 'invalid_path'), ('Plans/../file.pdf', 1, 'invalid_path'),
            ('/Plans/file.pdf', 1, 'invalid_path'), ('Plans/dir\\file.pdf', 1, 'invalid_path'),
            ('file.pdf', 1, 'invalid_folder'), ('Plans/bad.exe', 1, 'unsupported_format'),
            ('Plans/empty.pdf', 0, 'invalid_size'), ('Plans/large.pdf', ingestion.MAX_UPLOAD_BYTES + 1, 'invalid_size'),
        ]:
            with self.subTest(path=path):
                self.assertEqual(ingestion.folder_errors([original, (path, size)]), [dict(index=1, reason=reason)])
        for entries in ([], [original] * (ingestion.MAX_FOLDER_FILES + 1)):
            with self.assertRaisesRegex(ingestion.IngestionError, 'invalid_file_count'):
                ingestion.folder_errors(entries)
        with patch.object(ingestion, 'MAX_FOLDER_BYTES', 1024):
            self.assertEqual(ingestion.folder_errors([original, ('Plans/map.png', 1)]), [dict(index=1, reason='folder_too_large')])


class PreviewPdf(unittest.IsolatedAsyncioTestCase):
    async def test_local_reader_rejects_partial_protected_and_oversized_pdfs(self):
        from fde.preview import PreviewPdfAnalyzer, SAMPLE_PDF

        analyzer = PreviewPdfAnalyzer('tenant', AsyncMock(return_value=True))
        writer = PdfWriter(clone_from=io.BytesIO(SAMPLE_PDF))
        writer.add_blank_page(width=400, height=500)
        stream = io.BytesIO()
        writer.write(stream)
        for data, reason in [(stream.getvalue(), 'pdf_text_required'), (pdf(protected=True), 'pdf_protected'),
                             (pdf(pages=101), 'pdf_too_large')]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ingestion.IngestionError, reason):
                await analyzer.analyze('Files/Guide.pdf', data)
        analyzer.scan.return_value = False
        with patch.object(ingestion, 'inspect_file') as inspect:
            with self.assertRaisesRegex(ingestion.IngestionError, 'scan_not_cleared'):
                await analyzer.analyze('Files/Guide.pdf', SAMPLE_PDF)
            inspect.assert_not_called()


class StructuredEvidence(unittest.TestCase):
    def test_pdf_page_spans_keep_exact_locations_and_unmapped_text(self):
        from fde.indexing import passages

        first, second = 'Plan \U0001f5c2', 'Retention: 45 days'
        middle = '\nSection title\n'
        offset = len(first+middle)
        pages = [dict(pageNumber=1, spans=[dict(offset=0, length=len(first))]),
                 dict(pageNumber=2, spans=[dict(offset=offset, length=len(second))])]
        content = dict(markdown=first+middle+second, startPageNumber=1, endPageNumber=2, pages=pages,
                       tables=[dict(source='D(2,1,2,3,4)', cells=[dict(rowIndex=0, columnIndex=0, content='45')])],
                       figures=[dict(id='2.1', span=dict(offset=offset, length=4), description='Diagram')])
        evidence = dict(contents=[content], tables=[])
        parts = list(passages(evidence))
        self.assertEqual([(item[1], item[2]) for item in parts[:3]], [('p. 1',first), ('pp. 1-2',middle), ('p. 2',second)])
        self.assertEqual([item[1] for item in parts[3:]], ['p. 2, table 1', 'p. 2, figure 2.1'])
        with patch.dict(content, chunks=[dict(span=dict(offset=offset, length=len(second)), embedding=[1.0])]):
            self.assertEqual(next(passages(evidence)), ('section', 'p. 2, chunk 1', second, False, [1.0]))
        for target, change in [(pages[1], dict(pageNumber=3)), (pages[1]['spans'][0], dict(offset=0)),
                               (pages[0]['spans'][0], dict(length=999)), (content['tables'][0], dict(source='D(9)'))]:
            with patch.dict(target, change), self.assertRaises(ingestion.IngestionError):
                list(passages(evidence))

    def test_native_chunks_and_visual_evidence_stay_bound(self):
        from fde.indexing import Scope, documents

        scope = Scope('tenant:api', 'plans', 2, 'g:example')
        entry = dict(position=1, digest='a' * 64, image_kind='document')
        content = dict(markdown='diagram', startPageNumber=4, chunks=[dict(span=dict(offset=0, length=7))],
                       tables=[dict(cells=[dict(rowIndex=0, columnIndex=0, content='West')])],
                       figures=[dict(id='4.1', caption=dict(content='Network'), labels=['Hub', 'Spoke'],
                                     description='Possible link', mermaid='graph LR; Hub --> Spoke')])
        records = documents(scope, entry, dict(contents=[content], tables=[]))
        self.assertEqual([item['kind'] for item in records], ['section', 'table', 'figure', 'interpretation', 'interpretation'])
        self.assertIn('Hub', records[2]['content'])
        self.assertTrue(all(item['generated'] for item in records[3:]))
        self.assertTrue(all('p. 4' in item['location'] and item['scope'] == scope.name and item['acl'] == 'g:example'
                            and item['version'] == 2 and item['position'] == 1 for item in records))
        content['chunks'] = [dict(span=dict(offset=0, length=8))]
        with self.assertRaisesRegex(ingestion.IngestionError, 'incomplete_chunk'):
            documents(scope, entry, dict(contents=[content], tables=[]))

    def test_csv_sums_every_matching_row_without_executing_formulas(self):
        from fde.structured import column_total, csv_table

        data = b'Area,Cost,Label\r\nWest,0.10,=2+2\r\nEast,800,a\r\nWest,0.20,"x,y"\r\n'
        self.assertEqual(ingestion.inspect_file('.csv', data), ('text/csv', None))
        table = csv_table(data)
        self.assertEqual(table['rows'][1]['cells'][2]['kind'], 'text')
        self.assertEqual(column_total(table, 'Cost', match={'Area': 'West'}),
                         dict(sheet='CSV', column='Cost', count=2, value='0.30', cells=['B2', 'B4']))
        for invalid in (b'\xff', b'a,b\nno', b'one row', b'x\x00y\n3'):
            with self.assertRaises(ingestion.IngestionError):
                ingestion.inspect_file('.csv', invalid)
        with self.assertRaisesRegex(ingestion.IngestionError, 'incomplete_total'):
            column_total(table, 'Label')

    def test_workbook_keeps_coordinates_and_blocks_incomplete_totals(self):
        from openpyxl import Workbook
        from fde.structured import column_total, workbook_tables

        book = Workbook()
        sheet = book.active
        sheet.title = 'Capacity'
        sheet.append(['Area', 'Nodes'])
        sheet.append(['West', 2])
        sheet.append(['East', 5])
        stream = io.BytesIO()
        book.save(stream)
        table, = workbook_tables(stream.getvalue())
        self.assertEqual(column_total(table, 'Nodes')['value'], '7')
        sheet.append(['Total', '=SUM(B2:B3)'])
        sheet.merge_cells('C1:D1')
        sheet.row_dimensions[3].hidden = True
        sheet.column_dimensions['D'].hidden = True
        hidden = book.create_sheet('Restricted')
        hidden.append(['Do not surface'])
        hidden.sheet_state = 'hidden'
        stream = io.BytesIO()
        book.save(stream)
        table, = workbook_tables(stream.getvalue())
        self.assertEqual(table['sheet'], 'Capacity')
        self.assertNotIn('East', str(table))
        self.assertNotIn('Do not surface', str(table))
        self.assertEqual(set(table['warnings']), {'hidden_sheet', 'hidden_column', 'hidden_row', 'merged_cells', 'missing_formula_result'})
        with self.assertRaisesRegex(ingestion.IngestionError, 'incomplete_total'):
            column_total(table, 'Nodes')


def graph_release(binding, manifest, mode):
    def pin(name):
        return dict(name='synthetic-'+name, etag='"v1"')

    release = dict(mode=mode, binding=binding, manifest=manifest, generation='test-generation', build_plan='approved-build',
                   expires_at=int(time.time())+3600, synthetic=True, preview_and_cost_approved=True, readers_verified=True,
                   uniform_unlabelled_text=True, soft_delete_without_versioning=True, blob_source=pin('blob'),
                   sync_end='2026-12-22T10:00:00Z', base=pin(mode+'-base'))
    if mode == 'entity':
        return dict(release, graph=pin('edges'))
    return dict(release, source=pin('source'), content=pin('content'), topics=pin('topics'), retrieval_plan='approved-retrieval')


class GraphContract(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from fde.graph_checks import graph_binding, text_manifest
        from fde.indexing import Scope, identifier

        self.scope = Scope('tenant:app', uuid4().hex, 4, 'group:platform')
        self.row = dict(id=self.scope.source, provider='folder', status='Ready', version=4, revision=9, binding=None,
                        index=self.scope.name, approved_scope='approved', analysis={'digest':'analysis'},
                        files=[dict(digest='app', version=4, state='Cleared'), dict(digest='network', version=4, state='Cleared')])
        self.records = [dict(id=identifier(text), content=text, position=position, location='p. 1', generated=False,
                             acl=self.scope.acl, version=4, source=self.scope.source, scope=self.scope.name)
                        for position, text in enumerate(['Checkout uses API.', 'API connects to Subnet1.'])]
        self.binding = graph_binding(self.scope, self.row)
        self.manifest = text_manifest(self.records)

    async def test_native_graph_queries_are_read_only_and_pinned(self):
        import httpx
        from fde.foundry_index import FoundryIndex
        from fde.graph_checks import approved_graphs
        from fde.graph_reader import GraphReader

        storage = f'/subscriptions/{uuid4()}/resourceGroups/example/providers/Microsoft.Storage/storageAccounts/synthetic'
        releases = approved_graphs(json.dumps([graph_release(self.binding, self.manifest, mode) for mode in ('entity', 'topic')]))
        container = 'fde-graph-'+self.binding[:40]
        blob = dict(kind='azureBlob', azureBlobParameters=dict(containerName=container, connectionString='ResourceId='+storage,
                    graphExtraction={'ontology':{'name':'example'}}, createdResources=dict(index='synthetic-content', graphIndex='synthetic-edges')))
        source = dict(kind='searchIndex', searchIndexParameters=dict(searchIndexName='synthetic-content',
                      searchFields=[dict(name='snippet_vector')], sourceDataFields=[dict(name=name) for name in ['uid', 'snippet', 'blob_url']]))
        vector = dict(type='Collection(Edm.Single)', dimensions=3072, vectorSearchProfile='fde', searchable=True, retrievable=True)
        embedding = dict(resourceUri='https://example-model.openai.azure.com', deploymentId='text-embedding-3-large',
                 modelName='text-embedding-3-large')
        vectorizer = dict(name='query', kind='azureOpenAI', azureOpenAIParameters=embedding)
        search = dict(profiles=[dict(name='fde', algorithm='graph', vectorizer='query')], vectorizers=[vectorizer],
                  algorithms=[dict(name='graph', kind='hnsw')],
                      topicGraphProfiles=[dict(name='link', indexName='synthetic-topics')])
        definitions = {'synthetic-blob':blob, 'synthetic-source':source, 'synthetic-edges':{},
            'synthetic-content':dict(vectorSearch=search, fields=[dict(vector, name='snippet_vector', topicGraphProfile='link')]),
            'synthetic-topics':dict(vectorSearch=search, fields=[dict(vector, name='object_vector'), dict(name='subject_id',type='Edm.String')])}
        for mode in ('entity', 'topic'):
            entity = mode == 'entity'
            definitions['synthetic-'+mode+'-base'] = dict(knowledgeSources=[dict(name='synthetic-blob' if entity else 'synthetic-source')],
                outputMode='extractiveData', retrievalInstructions='Use graph_search', retrievalReasoningEffort=dict(kind='low' if entity else 'minimal'),
                models=[dict(kind='azureOpenAI', azureOpenAIParameters=dict(resourceUri='https://example-model.openai.azure.com',
                            deploymentId='gpt-5.4-mini'))])
        payloads, changes = [], {}
        sync = dict(lastSynchronizationState=dict(endTime='2026-12-22T10:00:00Z', itemsUpdatesFailed=0))

        def handle(request):
            self.assertEqual(request.url.params['api-version'], '2026-11-01-preview')
            name = request.url.path.split("'")[1]
            if request.method == 'GET':
                self.assertEqual(request.headers['authorization'], 'Bearer configuration')
                if request.url.path.endswith('/status'):
                    return httpx.Response(200, json=sync)
                return httpx.Response(200, headers={'etag':'"v1"'}, json=dict(name=name, **definitions[name]))
            self.assertEqual(request.method, 'POST')
            self.assertTrue(request.url.path.endswith('/retrieve'))
            self.assertEqual(request.headers['authorization'], 'Bearer reader')
            body = json.loads(request.content)
            params, = body['knowledgeSourceParams']
            payloads.append(params)
            entity = params['kind'] == 'azureBlob'
            refs = [dict(graphIndexName='synthetic-edges', activitySource=1)] if entity else []
            for record in self.records:
                data = dict(blob_url=f"https://synthetic.blob.core.windows.net/{container}/{record['id']}.txt",
                            uid=record['id'], snippet=record['content'], snippet_parent_id='parent')
                data.update(changes)
                refs.append(dict(type=params['kind'], activitySource=1, docKey=record['id'], sourceData=data))
            activity = [dict(id=1, type='graphSearch' if entity else 'searchIndex', knowledgeSourceName=params['knowledgeSourceName'])]
            return httpx.Response(200, json=dict(activity=activity, references=refs))

        config = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='configuration')))
        reader = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='reader')))
        index = FoundryIndex('example-service', 'example-model', configuration=config, reader=reader, writer=None,
                             embeddings=None, transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(index.close)
        graphs = GraphReader(index, storage, releases)
        entity = releases[self.binding, 'entity']
        topic = releases[self.binding, 'topic']
        authorize = AsyncMock()
        for release in (entity, topic):
            result = await graphs.retrieve(release, self.records, 'What connects Checkout to Subnet1?', authorize=authorize)
            self.assertEqual(result['chunks'], [item['id'] for item in self.records])
            self.assertIsNone(result['cost_usd'])
        self.assertEqual(payloads[0]['graphParameters']['provenance']['kind'], 'hydrate')
        self.assertEqual(payloads[1]['topicGraph']['kind'], 'diverse')
        await graphs.retrieve(topic, self.records, 'Same question', standard=True, authorize=authorize)
        self.assertEqual(payloads[2]['topicGraph'], {'kind':'none'})
        self.assertEqual(authorize.await_count, 3)
        for target, drift in [(sync, {'currentSynchronizationState':{'startTime':'now'}}),
                              (definitions['synthetic-entity-base'], {'knowledgeSources':[dict(name='unchecked')]}),
                              (blob['azureBlobParameters'], {'containerName':'elsewhere'})]:
            with patch.dict(target, drift), self.assertRaises(ingestion.IngestionError):
                await graphs.retrieve(entity, self.records, 'Blocked before retrieval', authorize=authorize)
        for target, drift in [(search['topicGraphProfiles'][0], dict(indexName='other')),
                              (search, dict(vectorizers=[])), (search, dict(vectorizers=[vectorizer, vectorizer])),
                              (search['profiles'][0], dict(vectorizer='other')), (vectorizer, dict(kind='customWebApi')),
                              (embedding, dict(resourceUri='https://other.openai.azure.com')),
                              (embedding, dict(deploymentId='other')), (embedding, dict(authIdentity={'type':'other'}))]:
            with patch.dict(target, drift), self.assertRaises(ingestion.IngestionError):
                await graphs.retrieve(topic, self.records, 'Blocked before retrieval', authorize=authorize)
        with patch.dict(releases, clear=True), self.assertRaisesRegex(ingestion.IngestionError, 'stale_graph'):
            await graphs.retrieve(entity, self.records, 'Already revoked', authorize=authorize)
        with patch.dict(releases), self.assertRaisesRegex(ingestion.IngestionError, 'stale_graph'):
            await graphs.retrieve(topic, self.records, 'Release removed during read', authorize=AsyncMock(side_effect=releases.clear))
        self.assertEqual(len(payloads), 3)
        for drift in [{'snippet':'uncited content'}, {'blob_url':'https://example.invalid/another.txt'}]:
            with patch.dict(changes, drift), self.assertRaises(ingestion.IngestionError):
                await graphs.retrieve(entity, self.records, 'Reject unverifiable results', authorize=authorize)
        with self.assertRaises(ingestion.IngestionError):
            await index.request(config, 'PUT', '/indexes', version='2026-11-01-preview')

    @unittest.skipUnless(importlib.util.find_spec('infra.knowledge_check'), 'Operator tool is not part of this copy')
    def test_graph_metadata_matches_exact_corpus_without_activating_a_release(self):
        from fde.graph_checks import graph_container
        from infra.knowledge_check import graph_metadata

        corpus = dict(binding=self.binding, manifest=self.manifest, container=graph_container(self.binding), chunks=2)
        entity, topic = [graph_release(self.binding, self.manifest, mode) for mode in ('entity', 'topic')]
        entity['sync_end'] = topic['sync_end'] = '2025-01-01T00:00:00Z'
        report = graph_metadata(corpus, [topic, entity])
        self.assertEqual(report, dict(mode='local-metadata-only', contract='2026-11-01-preview', chunks=2,
                                      candidates=['entity','topic'], live_verified=False, enabled=False))
        self.assertEqual(graph_metadata(corpus, [topic])['candidates'], ['topic'])
        for change in (dict(container='originals'), dict(chunks=True), dict(chunks=0), dict(chunks=5001),
                       dict(source='unapproved'), dict(binding='f'*64), dict(manifest='a'*64)):
            with self.assertRaises(ValueError):
                graph_metadata(dict(corpus, **change), [entity])
        for change in (dict(sync_end='2099-01-01T00:00:00Z'), dict(sync_end='2025-01-02'), dict(expires_at=1),
                       dict(sync_end='2025-01-02T01:00:00Z'), dict(content=entity['graph']), dict(base=entity['base']),
                       dict(blob_source=dict(entity['blob_source'], etag='different')), dict(readers_verified=False),
                       dict(readers_verified=1), dict(synthetic=1), dict(unexpected='sensitive-detail')):
            with self.assertRaises(ValueError) as failure:
                graph_metadata(corpus, [entity,dict(topic, **change)])
            self.assertNotIn('sensitive-detail', str(failure.exception))
        operator = uuid4()
        grant = dict(binding=self.binding, manifest=self.manifest, operator=str(operator), approval='test-only',
                     expires_at=int(time.time())+600, synthetic=True, uniform_unlabelled_text=True)
        self.assertEqual(graph_metadata(corpus, [grant], operator=operator)['candidates'], ['handoff'])
        for invalid in ([], [grant,grant], [entity], [dict(grant, operator=str(uuid4()))], [dict(grant, expires_at=1)]):
            with self.assertRaises(ValueError):
                graph_metadata(corpus, invalid, operator=operator)

    @unittest.skipUnless(importlib.util.find_spec('infra.knowledge_check'), 'Operator tool is not part of this copy')
    def test_graph_metadata_cli_is_offline_redacted_and_distinct_from_runtime(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from fde.graph_checks import graph_container
        from infra import knowledge_check

        operator = str(uuid4())
        fingerprint = dict(binding=self.binding, manifest=self.manifest, container=graph_container(self.binding), chunks=2)
        release = dict(graph_release(self.binding, self.manifest, 'entity'), sync_end='2025-01-01T00:00:00Z')
        grant = dict(binding=self.binding, manifest=self.manifest, operator=operator, approval='test-only',
                     expires_at=int(time.time())+600, synthetic=True, uniform_unlabelled_text=True)
        with TemporaryDirectory() as folder, patch.object(knowledge_check, 'AzureCliCredential') as credential, \
                patch.object(knowledge_check.httpx, 'Client') as client:
            source, candidate = Path(folder)/'fingerprint.json', Path(folder)/'candidate.json'
            source.write_text(json.dumps(fingerprint))
            corpus = ['--graph-corpus', str(source)]
            releases = ['--graph-releases', str(candidate)]
            handoff = ['--graph-handoff', str(candidate)]
            owner = ['--graph-operator', operator]

            def check(flags, *, invalid=False):
                with patch('sys.argv', ['knowledge_check', *flags]), patch('sys.stdout', new_callable=io.StringIO) as stdout, \
                        patch('sys.stderr', new_callable=io.StringIO) as stderr:
                    if invalid:
                        with self.assertRaises(SystemExit) as stopped:
                            knowledge_check.main()
                        self.assertEqual(stopped.exception.code, 2)
                    else:
                        self.assertEqual(knowledge_check.main(), 0)
                    for private in (folder, self.binding, self.manifest, operator, 'test-only', 'hidden-input', release['base']['name']):
                        self.assertNotIn(private, stdout.getvalue()+stderr.getvalue())
                    if not invalid:
                        return json.loads(stdout.getvalue())

            candidate.write_text(json.dumps([release]))
            self.assertEqual(check(corpus+releases)['candidates'], ['entity'])
            candidate.write_text(json.dumps([grant]))
            self.assertEqual(check(corpus+handoff+owner)['candidates'], ['handoff'])
            check(corpus+handoff+['--graph-operator','hidden-input'], invalid=True)
            for flags in (corpus, corpus+releases+owner, corpus+handoff, corpus+releases+handoff,
                          corpus+releases+['--runtime'], corpus+releases+['--search-capacity'],
                          corpus+releases+['--archive', str(candidate)], ['--local','worker', *handoff, *owner],
                          ['--subscription',str(uuid4()), *releases], ['--subscription',str(uuid4()), *corpus, *releases]):
                check(flags, invalid=True)
            for raw in ('[', '[{"name":1,"name":"hidden-input"}]', ' '*65537,
                        json.dumps([dict(release, unexpected='hidden-input')])):
                candidate.write_text(raw)
                check(corpus+releases, invalid=True)
            credential.assert_not_called()
            client.assert_not_called()

    def test_only_current_approved_graphs_are_selectable(self):
        from fde.graph_checks import approved_graphs, available_graphs

        entity, topic = [graph_release(self.binding, self.manifest, mode) for mode in ('entity', 'topic')]
        self.assertFalse(approved_graphs('[]'))
        registry = approved_graphs(json.dumps([entity, topic]))
        self.assertEqual(set(available_graphs(registry, self.scope, self.row)), {'entity', 'topic'})
        for changed in [dict(revision=10), dict(analysis={'digest':'changed'}), dict(status='Paused'), dict(binding='remote')]:
            self.assertFalse(available_graphs(registry, self.scope, dict(self.row, **changed)))
        with patch('fde.graph_checks.time', return_value=time.time()+7200):
            self.assertFalse(available_graphs(registry, self.scope, self.row))
        for invalid in [[entity, entity], [dict(entity, readers_verified=False)], [dict(topic, topics=topic['content'])],
                        [dict(topic, retrieval_plan=topic['build_plan'])], [entity, dict(topic, binding='d'*64)],
                        [dict(entity, preview_and_cost_approved=False)], [dict(entity, source_url='https://elsewhere.invalid')]]:
            with self.assertRaises(ValueError):
                approved_graphs(json.dumps(invalid))


class SearchContract(unittest.IsolatedAsyncioTestCase):
    async def test_embedding_batches_preserve_native_vectors_and_search_order(self):
        import httpx
        from fde.foundry_index import EMBEDDING_BATCH_BYTES, FoundryIndex
        from fde.indexing import CHUNK_SIZE, Scope

        scope = Scope('tenant:api', 'plans', 3, 'group:platform')
        records = [dict(id=str(number), scope=scope.name, source=scope.source, acl=scope.acl, version=3,
                        content=f'{number:02d}'+('\u00e9' if number % 4 == 0 else 'a')*(CHUNK_SIZE-2))
                   for number in range(32)]
        records[10]['vector'] = [10, 0]
        batches, uploads = [], []

        async def generate(input, **options):
            self.assertLessEqual(sum(len(text.encode('utf-8')) for text in input), EMBEDDING_BATCH_BYTES)
            batches.append([int(text[:2]) for text in input])
            return SimpleNamespace(data=[SimpleNamespace(index=number, embedding=[int(text[:2]), 0])
                                         for number, text in reversed(list(enumerate(input)))])

        def upload(request):
            items = json.loads(request.content)['value']
            uploads.append([item['vector'][0] for item in items])
            return httpx.Response(200, json=dict(value=[dict(key=item['id'], status=True, statusCode=201) for item in items]))

        writer = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='ingestion')))
        index = FoundryIndex('example-search', 'example-model', configuration=None, writer=writer, reader=None,
                             embeddings=SimpleNamespace(create=generate), dimensions=2, transport=httpx.MockTransport(upload))
        self.addAsyncCleanup(index.close)
        authorize = AsyncMock()
        self.assertEqual(await index.write_documents(scope, records, authorize=authorize), 32)
        self.assertGreater(len(batches), 1)
        self.assertEqual([number for batch in batches for number in batch], [number for number in range(32) if number != 10])
        self.assertEqual(uploads, [list(range(32))])
        self.assertEqual(authorize.await_count, len(batches)+1)

    async def test_embedding_throttle_rechecks_access_before_search_upload(self):
        import httpx
        from azure.core.credentials import AccessToken
        from azure.identity.aio import get_bearer_token_provider
        from openai import AsyncOpenAI
        from fde.foundry_index import FoundryIndex, SEARCH_SCOPE
        from fde.indexing import Scope
        from fde.runtime import FOUNDRY_SCOPE

        scope = Scope('tenant:api', 'plans', 3, 'group:platform')
        record = dict(id='first', scope=scope.name, source=scope.source, acl=scope.acl, version=3, content='Synthetic passage')
        calls = []
        failures = [(429, {'retry-after-ms':'3000'})]

        class Identity:
            async def get_token(self, audience, **kwargs):
                return AccessToken('writer' if audience == SEARCH_SCOPE else 'embedding', int(time.time()) + 3600)

        def handle(request):
            if request.url.host == 'example-model.openai.azure.com':
                self.assertEqual(request.url.path, '/openai/v1/embeddings')
                self.assertEqual(request.headers['authorization'], 'Bearer embedding')
                self.assertEqual(json.loads(request.content)['model'], 'text-embedding-3-large')
                calls.append('embed')
                if failures:
                    code, headers = failures.pop(0)
                    return httpx.Response(code, headers=headers, json={'error':{'message':'private detail'}})
                return httpx.Response(200, json=dict(object='list', model='text-embedding-3-large',
                                      data=[dict(index=0, object='embedding', embedding=[0.2, 0.3])],
                                      usage=dict(prompt_tokens=2, total_tokens=2)))
            self.assertEqual(request.url.host, 'example-search.search.windows.net')
            self.assertEqual(request.headers['authorization'], 'Bearer writer')
            self.assertEqual(json.loads(request.content)['value'][0]['vector'], [0.2, 0.3])
            calls.append('upload')
            return httpx.Response(200, json=dict(value=[dict(key='first', status=True, statusCode=201)]))

        identity = Identity()
        client = AsyncOpenAI(base_url='https://example-model.openai.azure.com/openai/v1/', max_retries=0,
                             api_key=get_bearer_token_provider(identity, FOUNDRY_SCOPE),
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        self.addAsyncCleanup(client.close)
        index = FoundryIndex('example-search', 'example-model', configuration=None, reader=None, writer=identity,
                             embeddings=client.embeddings, dimensions=2, transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(index.close)
        authorize = AsyncMock()
        with patch('fde.foundry_index.asyncio.sleep', new_callable=AsyncMock) as delay:
            self.assertEqual(await index.write_documents(scope, [record], authorize=authorize), 1)
        delay.assert_awaited_once_with(3)
        self.assertEqual(calls, ['embed', 'embed', 'upload'])
        self.assertEqual(authorize.await_count, 3)

        for code, headers, expected, attempts in (
                (429, {'Retry-After':'60'}, 'embedding_throttled', 3),
            (429, {}, 'embedding_throttled', 3),
                (429, {'Retry-After':'900'}, 'embedding_throttled', 1),
                (403, {}, 'embedding_access', 1), (404, {}, 'embedding_deployment', 1),
                (400, {}, 'embedding_rejected', 1), (503, {}, 'embedding_unavailable', 1)):
            with self.subTest(code=code, headers=headers):
                calls.clear()
                failures[:] = [(code, headers)] * attempts
                record.pop('vector', None)
                authorize.reset_mock()
                with patch('fde.foundry_index.asyncio.sleep', new_callable=AsyncMock) as delay, \
                        self.assertRaisesRegex(ingestion.IngestionError, '^'+expected+'$'):
                    await index.write_documents(scope, [record], authorize=authorize)
                self.assertEqual(calls, ['embed'] * attempts)
                self.assertEqual(authorize.await_count, attempts)
                self.assertEqual(delay.await_count, attempts-1)
                if attempts == 3:
                    self.assertEqual([call.args[0] for call in delay.await_args_list], [60, 60] if headers else [20, 40])
                self.assertNotIn('vector', record)

        calls.clear()
        failures.append((429, {'Retry-After':'1'}))
        authorize.side_effect = [None, ingestion.IngestionError('publication_paused')]
        with patch('fde.foundry_index.asyncio.sleep', new_callable=AsyncMock), \
                self.assertRaisesRegex(ingestion.IngestionError, 'publication_paused'):
            await index.write_documents(scope, [record], authorize=authorize)
        self.assertEqual(calls, ['embed'])

    async def test_search_transport_failure_does_not_replay_upload(self):
        import httpx
        from fde.foundry_index import FoundryIndex
        from fde.indexing import Scope

        scope = Scope('tenant:api', 'plans', 3, 'group:platform')
        record = dict(id='first', scope=scope.name, source=scope.source, acl=scope.acl, version=3, vector=[0.2, 0.3])
        writer = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='ingestion')))
        handler = Mock(side_effect=[httpx.ReadTimeout('private response'), httpx.Response(403)])
        index = FoundryIndex('example-search', 'example-model', configuration=None, writer=writer, reader=None,
                             embeddings=AsyncMock(), dimensions=2, transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(index.close)
        for reason in ('search_upload_unconfirmed', 'search_write_access'):
            with self.assertRaisesRegex(ingestion.IngestionError, '^'+reason+'$'):
                await index.write_documents(scope, [record])
        self.assertEqual(handler.call_count, 2)
        index.embeddings.create.assert_not_awaited()

    async def test_mixed_indexing_retries_only_transient_passages_without_embedding_twice(self):
        import httpx
        from fde.foundry_index import FoundryIndex
        from fde.indexing import Scope

        scope = Scope('tenant:api', 'plans', 3, 'group:platform')
        records = [dict(id=key, scope=scope.name, source=scope.source, acl=scope.acl, version=3, content=key)
                   for key in ('first', 'second')]
        first = dict(key='first', status=True, statusCode=201)
        second = dict(key='second', status=True, statusCode=200)
        busy = dict(second, status=False, statusCode=503, errorMessage='private detail')
        sent, responses = [], []

        def handle(request):
            self.assertEqual((request.method, request.url.path), ('POST', f"/indexes('{scope.name}')/docs/search.index"))
            self.assertEqual(request.headers['authorization'], 'Bearer ingestion')
            batch = json.loads(request.content)['value']
            self.assertTrue(all(item['@search.action']=='upload' and item['vector']==[0.2, 0.3] for item in batch))
            sent.append([item['id'] for item in batch])
            return responses.pop(0)

        writer = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='ingestion')))
        embed = AsyncMock()
        embed.create.return_value.data = [SimpleNamespace(index=number, embedding=[0.2, 0.3]) for number in range(2)]
        index = FoundryIndex('example-search', 'example-model', configuration=None, writer=writer, reader=None,
                             embeddings=embed, dimensions=2, transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(index.close)
        authorize = AsyncMock()
        delay = self.enterContext(patch('fde.foundry_index.asyncio.sleep', new_callable=AsyncMock))
        responses.extend([httpx.Response(207, json=dict(value=[busy, first]), headers={'Retry-After':'3'}),
                          httpx.Response(429, headers={'x-ms-retry-after-ms':'4000'}),
                          httpx.Response(200, json=dict(value=[second]))])
        self.assertEqual(await index.write_documents(scope, records, authorize=authorize), 2)
        self.assertEqual(sent, [['first','second'], ['second'], ['second']])
        self.assertEqual([call.args[0] for call in delay.await_args_list], [3,4])
        self.assertEqual(authorize.await_count, 4)
        embed.create.assert_awaited_once()
        delay.reset_mock()
        for result in ([first], [first,first], [first,dict(second,key='other')], [first,dict(busy,statusCode=400)],
                       [first,dict(second,statusCode=503)], [first,dict(second,status=1)]):
            responses.append(httpx.Response(207, json=dict(value=result)))
            with self.assertRaisesRegex(ingestion.IngestionError, '^partial_index$'):
                await index.write_documents(scope, records, authorize=authorize)
        with self.assertRaisesRegex(ingestion.IngestionError, 'invalid_document_keys'):
            await index.write_documents(scope, records[:1]*2, authorize=authorize)
        responses.append(httpx.Response(503, headers={'Retry-After':'900'}))
        with self.assertRaisesRegex(ingestion.IngestionError, 'index_retry_limit'):
            await index.write_documents(scope, records, authorize=authorize)
        delay.assert_not_awaited()
        responses.extend(httpx.Response(503) for _ in range(3))
        with self.assertRaisesRegex(ingestion.IngestionError, 'index_retry_limit'):
            await index.write_documents(scope, records, authorize=authorize)
        self.assertEqual(delay.await_count, 2)
        sent.clear()
        responses.append(httpx.Response(207, json=dict(value=[busy, first])))
        authorize.side_effect = [None, ingestion.IngestionError('publication_paused')]
        with self.assertRaisesRegex(ingestion.IngestionError, 'publication_paused'):
            await index.write_documents(scope, records, authorize=authorize)
        self.assertEqual(sent, [['first','second']])
        self.assertFalse(responses)
        embed.create.assert_awaited_once()

    async def test_index_readback_matches_all_scoped_chunks_without_content(self):
        import httpx
        from fde.foundry_index import FoundryIndex
        from fde.indexing import Scope, identifier

        scope = Scope('tenant:api', 'plans', 3, 'group:platform')
        records = [dict(id=identifier(number), scope=scope.name, source=scope.source, version=3, acl=scope.acl,
                        digest=identifier('file', number//500), position=number//500, content='Not requested')
                   for number in range(1001)]
        requests = []
        responses = []

        def search(request):
            self.assertEqual(request.url.path, f'/indexes/{scope.name}/docs/search')
            self.assertEqual(request.url.params['api-version'], '2026-10-01')
            self.assertEqual(request.headers['authorization'], 'Bearer reader')
            body = json.loads(request.content)
            self.assertEqual(body['select'], 'id,scope,source,version,acl,position,digest')
            self.assertEqual(body['minimumCoverage'], 100)
            self.assertIn("source eq 'plans' and version eq 3 and acl eq 'group:platform'", body['filter'])
            self.assertNotIn('Not requested', str(body))
            requests.append(body)
            return httpx.Response(200, json=responses.pop(0))

        reader = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='reader')))
        index = FoundryIndex('example-search', 'example-model', configuration=object(), writer=None, reader=reader,
                             embeddings=None, transport=httpx.MockTransport(search))
        self.addAsyncCleanup(index.close)
        hits = [{key:value for key, value in item.items() if key!='content'} for item in records]
        responses.extend([dict(value=[]), dict(value=hits[:1000][::-1]), dict(value=hits[1000:])])
        authorize = AsyncMock()
        with patch('fde.foundry_index.asyncio.sleep', new_callable=AsyncMock) as delay:
            self.assertEqual(await index.verify_documents(scope, records, authorize=authorize), 1001)
            self.assertEqual(authorize.await_count, 3)
            delay.assert_awaited_once()
            self.assertEqual([body['top'] for body in requests], [1000, 1000, 1])
            self.assertIn(hits[-1]['id'], requests[-1]['filter'])
            self.assertNotIn(hits[0]['id'], requests[-1]['filter'])
            responses.extend([dict(value=hits[:1])]*3)
            with self.assertRaisesRegex(ingestion.IngestionError, 'partial_index'):
                await index.verify_documents(scope, records[:2])
        for bad in [dict(value=[hits[0], hits[0]]), dict(value=[hits[0], dict(hits[1], acl='other')]),
                    dict(value=[hits[0], dict(hits[1], digest='old')]), dict(value=[hits[0], dict(hits[1], position=1)]),
                    {'value':hits[:2], '@search.coverage':99}, {'value':hits[:2], '@odata.nextLink':'incomplete'}]:
            responses.append(bad)
            with self.assertRaises(ingestion.IngestionError):
                await index.verify_documents(scope, records[:2])
        self.assertFalse(responses)

    async def test_definition_checks_job_after_token_before_creating(self):
        import httpx
        from fde.foundry_index import FoundryIndex
        from fde.indexing import Scope

        events = []

        async def token(scope):
            events.append('token')
            return SimpleNamespace(token='configuration')

        async def paused():
            events.append('paused')
            raise ingestion.IngestionError('publication_paused')

        def handle(request):
            events.append(request.method)
            return httpx.Response(404)

        index = FoundryIndex('example-search', 'example-model', configuration=SimpleNamespace(get_token=token), reader=object(),
                             writer=None, embeddings=None, transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(index.close)
        scope = Scope('tenant:api', 'source', 3, 'group:team')
        for action, reads in ((index.prepare, 3), (index.bind, 1)):
            events.clear()
            with self.assertRaisesRegex(ingestion.IngestionError, 'publication_paused'):
                await action(scope, authorize=paused)
            self.assertEqual(events, ['token', 'GET']*reads+['token', 'paused'])

    async def test_remote_boundaries(self):
        from fde.dialogue import LEARN, LearnReader
        from fde.foundry_index import FoundryIndex

        with patch.dict(os.environ, FDE_RUN_LIVE='0'), self.assertRaisesRegex(ValueError, 'offline'):
            FoundryIndex('test-search', 'test-model', configuration=object(), writer=object(), reader=object(), embeddings=object())
        session = AsyncMock()
        session.call_tool.return_value = SimpleNamespace(isError=False, content=[SimpleNamespace(
            text='# Azure Backup\n\nA backup policy controls the backup schedule and retention of recovery points.')])
        reader = LearnReader(session)
        with self.assertRaises(KeyError):
            await reader('An arbitrary private question')
        session.call_tool.assert_not_awaited()
        result = await reader('Azure Backup')
        session.call_tool.assert_awaited_once_with('microsoft_docs_fetch', {'url': LEARN['Azure Backup'][0]})
        self.assertIn('retention', result['text'])

    async def test_search_readback_accepts_service_defaults_but_not_changed_credentials(self):
        import httpx
        from fde.foundry_index import FoundryIndex
        from fde.indexing import Scope

        scope = Scope('tenant:api', 'plans', 3, 'group:platform')
        headers = {'etag':'"release-one"'}

        def handle(request):
            self.assertEqual(request.method, 'GET')
            self.assertEqual(request.headers['Authorization'], 'Bearer configuration')
            kind = request.url.path[1:].partition('(')[0]
            return httpx.Response(200, headers=headers, json=definitions[kind])

        credential = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='configuration')))
        index = FoundryIndex('example-search', 'example-model', configuration=credential, reader=object(), writer=None,
                             embeddings=None, transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(index.close)
        definitions = dict(index.definitions(scope))
        base = definitions['knowledgebases']
        source = definitions['knowledgesources']['searchIndexParameters']
        source.update(baseFilter=None, searchFields=[])
        base.update(answerInstructions=None, retrievalInstructions=None)
        vector = definitions['indexes']['vectorSearch']['vectorizers'][0]['azureOpenAIParameters']
        planner = base['models'][0]['azureOpenAIParameters']
        for model in (vector, planner):
            model.update(resourceUri=index.resource+'/', apiKey=None, authIdentity=None)
        await index.inspect_binding(scope)
        for model in (vector, planner):
            for change in [dict(apiKey='unexpected'), dict(authIdentity={'type':'other'}),
                           dict(resourceUri=index.resource+'/another'), dict(deploymentId='unapproved')]:
                with patch.dict(model, change), self.assertRaisesRegex(ingestion.IngestionError, 'search_binding_changed'):
                    await index.inspect_binding(scope)
        for obj, change in [(source, dict(baseFilter='wrong')), (source, dict(searchFields=[dict(name='id')])),
                            (base, dict(retrievalInstructions='override')), (definitions['indexes'], dict(purviewEnabled=True))]:
            with patch.dict(obj, change), self.assertRaisesRegex(ingestion.IngestionError, 'search_binding_changed'):
                await index.inspect_binding(scope)
        with patch.dict(base, {'@odata.etag':'"other"'}), self.assertRaisesRegex(ingestion.IngestionError, 'incomplete_search'):
            await index.retire(scope)
        with patch.dict(base, clear=True), self.assertRaisesRegex(ingestion.IngestionError, 'incomplete_search'):
            await index.inspect_binding(scope)

    async def test_publication_checks_one_known_passage_without_model_query_rewriting(self):
        import httpx
        from fde.foundry_index import FoundryIndex
        from fde.indexing import Scope, identifier
        from fde.library import Library

        scope = Scope('tenant:api', 'plans', 1, 'group:platform')
        record = dict(id=identifier('cover'), source=scope.source, scope=scope.name, version=scope.version,
                      acl=scope.acl, content='Synthetic recovery policy')
        restrictions = []

        def handle(request):
            self.assertEqual(request.url.params['api-version'], '2026-10-01')
            if request.method == 'GET':
                return httpx.Response(200, json=definitions[request.url.path[1:].partition('(')[0]])
            body = json.loads(request.content)
            self.assertEqual(body['retrievalReasoningEffort'], {'kind':'minimal'})
            self.assertNotIn('messages', body)
            self.assertEqual(body['intents'], [dict(type='semantic', search='synthetic recovery policy')])
            self.assertEqual(body['outputMode'], 'extractiveData')
            self.assertTrue(body['includeActivity'])
            params, = body['knowledgeSourceParams']
            self.assertEqual(params['knowledgeSourceName'], scope.name)
            self.assertEqual(params['rerankerThreshold'], 0)
            self.assertTrue(params['failOnError'] and params['includeReferences'] and params['includeReferenceSourceData'])
            restriction = params['filterAddOn']
            self.assertIn(f"id eq '{record['id']}'", restriction)
            self.assertIn(f"scope eq '{scope.name}'", restriction)
            self.assertIn('version eq 1', restriction)
            restrictions.append(restriction)
            allowed = "source eq 'plans'" in restriction and "acl eq 'group:platform'" in restriction
            step = dict(id=0, type='searchIndex', knowledgeSourceName=scope.name, count=int(allowed))
            reference = dict(type='searchIndex', id='0', activitySource=0, docKey=record['id'], sourceData=record)
            return httpx.Response(200, json=dict(activity=[step], references=[reference] if allowed else [],
                                                response=[dict(content=[dict(type='text', text='[{"ref_id":"0"}]' if allowed else '[]')])]))

        def identity():
            return SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='test-only')))

        index = FoundryIndex('example-search', 'example-model', configuration=identity(), reader=identity(),
                             writer=None, embeddings=None, transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(index.close)
        definitions = dict(index.definitions(scope))
        authorize = AsyncMock()
        title = dict(record, id=identifier('heading'), content='# 1')
        with self.assertRaisesRegex(ingestion.IngestionError, 'probe_no_terms'):
            await Library.verify(SimpleNamespace(index=index), scope, [title], authorize=authorize)
        await Library.verify(SimpleNamespace(index=index), scope, [title, record], authorize=authorize)
        self.assertEqual(authorize.await_count, 3)
        self.assertEqual(restrictions, [restrictions[0], restrictions[0].replace("source eq 'plans'", "source eq 'outside'"),
                                       restrictions[0].replace("acl eq 'group:platform'", "acl eq 'denied'")])

    async def test_permission_probes_require_explicit_zero_results_not_pruned_matches(self):
        import httpx
        from fde.foundry_index import FoundryIndex
        from fde.indexing import Scope, identifier
        from fde.library import Library

        scope = Scope('tenant:api', 'plans', 1, 'group:platform')
        record = dict(id=identifier('test'), source=scope.source, scope=scope.name, version=scope.version,
                      acl=scope.acl, content='Synthetic recovery policy')
        plan = dict(type='modelQueryPlanning', id=0, inputTokens=81, outputTokens=14)
        search = dict(type='searchIndex', id=1, knowledgeSourceName=scope.name, count=0)
        reason = dict(type='agenticReasoning', id=2, reasoningTokens=12)
        empty = dict(response=[dict(role='assistant', content=[dict(type='text', text='[]')])], activity=[plan, search, reason])
        reference = dict(type='searchIndex', id='0', activitySource=1, docKey=record['id'], sourceData=record)
        calls = []

        def handle(request):
            self.assertEqual(request.url.params['api-version'], '2026-10-01')
            if request.method == 'GET':
                kind = request.url.path[1:].partition('(')[0]
                return httpx.Response(200, json=dict(definitions[kind], **{'@odata.etag':'"v1"'}))
            self.assertEqual(request.url.path, f"/knowledgebases('{scope.name}')/retrieve")
            params, = json.loads(request.content)['knowledgeSourceParams']
            restriction = params['filterAddOn']
            calls.append(restriction)
            if "source eq 'outside'" in restriction or "acl eq 'denied'" in restriction:
                return httpx.Response(200, json=empty)
            return httpx.Response(200, json=dict(activity=[plan, dict(search, count=1), reason], references=[reference]))

        def identity():
            return SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='test-only')))

        index = FoundryIndex('example-search', 'example-model', configuration=identity(), reader=identity(),
                             writer=None, embeddings=None, transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(index.close)
        definitions = dict(index.definitions(scope))
        authorize = AsyncMock()
        await Library.verify(SimpleNamespace(index=index), scope, [record], authorize=authorize)
        self.assertEqual(authorize.await_count, 3)
        self.assertIn("source eq 'outside'", calls[1])
        self.assertIn("acl eq 'denied'", calls[2])
        denied = dict(source=scope.source, acl='denied')
        with patch.dict(empty, references=[], response=[]):
            self.assertEqual(await index.retrieve(scope, 'test', **denied), [])
        no_role = dict(content=[dict(type='text', text='[]')])
        with patch.dict(empty, activity=[dict(search, id=0), reason], references=[], response=[no_role]):
            self.assertEqual(await index.retrieve(scope, 'test', probe_id=record['id'], **denied), [])
            for invalid in (dict(no_role, role='user'), dict(no_role, role=None), dict(no_role, role='system'),
                            dict(content=[dict(type='text', text='[{}]')]), dict(content=[dict(type='text', text='not JSON')]),
                            dict(content=[dict(type='text', text='[]'), dict(type='text', text='[1]')])):
                with patch.dict(empty, response=[invalid]), self.assertRaisesRegex(ingestion.IngestionError, 'unverified_empty_search'):
                    await index.retrieve(scope, 'test', probe_id=record['id'], **denied)
            for change in (dict(count=1), dict(count=None), dict(count=False), dict(warning='Pruned'), dict(error={'code':'error'})):
                with patch.dict(empty['activity'][0], change), self.assertRaises(ingestion.IngestionError):
                    await index.retrieve(scope, 'test', probe_id=record['id'], **denied)
        for changes in [dict(count=1), dict(count=None), dict(count=False), dict(count=-1),
                        dict(knowledgeSourceName=None), dict(knowledgeSourceName='other'), dict(id=0), dict(warning='Pruned')]:
            with patch.dict(search, changes), patch.dict(empty, references=[]), self.assertRaises(ingestion.IngestionError):
                await index.retrieve(scope, 'test', **denied)
        for changes in [dict(response=None), dict(response=[dict(role='assistant', content=[dict(type='text', text='[{}]')])]),
                        dict(activity=[plan, search, dict(search, id=3, count=2)]), dict(references=[reference]),
                        dict(warnings=['partial'])]:
            with patch.dict(empty, changes), self.assertRaises(ingestion.IngestionError):
                await index.retrieve(scope, 'test', **denied)
        for target, changes in [(reference, dict(activitySource=True)), (record, dict(version=True))]:
            with patch.dict(target, changes), self.assertRaises(ingestion.IngestionError):
                await index.retrieve(scope, 'test', source=scope.source, acl=scope.acl)

    async def test_managed_graph_contracts_and_direct_search(self):
        import httpx
        import numpy
        from fde.foundry_index import FoundryIndex
        from fde.graphs import CLASSES, RELATIONS, ManagedGraphs, ontology, topic_documents
        from fde.indexing import Scope, identifier

        terms = json.loads(ontology())['@graph']
        self.assertEqual(len(terms), len(CLASSES)+len(RELATIONS))
        self.assertTrue(all({source, target} <= CLASSES.keys() for source, target, _ in RELATIONS.values()))
        scope = Scope('tenant:api', 'plans', 1, 'group:platform')
        random = numpy.random.default_rng(1)
        records = [dict(id=identifier(number), generated=False, content='text',
                        vector=(numpy.eye(3)[number % 3] + random.normal(0, 0.01, 3)).tolist()) for number in range(30)]
        topics = topic_documents(scope, records)
        self.assertEqual(topics, topic_documents(scope, records))
        self.assertEqual(sum(item['passages'] for item in topics), 30)
        for axis in range(3):
            self.assertGreater(max(item['object_vector'][axis] for item in topics), 0.99)
        self.assertEqual(topic_documents(scope, records[:7]), [])

        definitions, searches, usage = {}, [], dict(usage=3, quota=15)
        hit = dict(id=records[0]['id'], scope=scope.name, source=scope.source, version=1, acl=scope.acl)
        account = '/subscriptions/x/resourceGroups/g/providers/Microsoft.Storage/storageAccounts/stexample'
        blob_url = f"https://stexample.blob.core.windows.net/graphs/{scope.name}/{records[0]['id']}.txt"
        edge = dict(id='edge', subject_id='a', object_id='b', chunk_id='chunk')
        chunk, lookups = dict(uid='chunk', blob_url=blob_url), []
        status = dict(lastSynchronizationState=dict(endTime='done', itemsUpdatesFailed=0, itemsUpdatesProcessed=30))

        def handle(request):
            path, version = request.url.path, request.url.params['api-version']
            body = json.loads(request.content) if request.content else None
            if path == '/servicestats':
                return httpx.Response(200, json=dict(counters=dict(indexesCount=usage)))
            if path.endswith('/status'):
                return httpx.Response(200, json=status)
            if path == "/indexes('made-graph')/docs/search":
                lookups.append(body)
                return httpx.Response(200, json=dict(value=[] if 'missing' in body['search'] else [edge]))
            if path.endswith("-entity-index')/docs/search"):
                return httpx.Response(200, json=dict(value=[chunk]))
            if path.endswith('/docs/search'):
                searches.append((version, body))
                return httpx.Response(200, json=dict(value=[hit]))
            if request.method == 'PUT':
                changed = path in definitions
                self.assertIn('if-match' if changed else 'if-none-match', request.headers)
                definitions[path] = body
                if 'azureBlobParameters' in body:
                    body['azureBlobParameters']['createdResources'] = dict(graphIndex='made-graph')
                return httpx.Response(204) if changed else httpx.Response(201, json=body)
            if request.method == 'DELETE':
                del definitions[path]
                return httpx.Response(204)
            return httpx.Response(200, json=definitions[path], headers={'etag':'"v1"'}) if path in definitions else httpx.Response(404)

        def identity():
            return SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='test-only')))

        index = FoundryIndex('example-search', 'example-model', configuration=identity(), reader=identity(),
                             writer=None, embeddings=None, dimensions=3, transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(index.close)
        graphs, authorize = ManagedGraphs(index, account, enabled=True), AsyncMock()
        await index.prepare(scope)
        self.assertTrue(await graphs.prepare(scope, authorize=authorize))
        self.assertTrue(await graphs.link(scope, 'text', authorize=authorize))
        content = definitions[f"/indexes('{scope.name}')"]
        self.assertEqual(content['vectorSearch']['topicGraphProfiles'][0]['indexName'], scope.name+'-topics')
        await index.inspect_index(scope)
        query = dict(acl=scope.acl, source=scope.source)
        for method in ('keyword', 'hybrid'):
            self.assertEqual(await index.search(scope, 'code -X+1', method=method, **query), [hit['id']])
        (topic_version, topic), (_, keyword), (hybrid_version, hybrid) = searches
        self.assertEqual((topic_version, topic['vectorQueries'][0]['topicGraph']['kind']), ('2026-11-01-preview', 'diverse'))
        self.assertEqual((keyword['search'], 'vectorQueries' in keyword), (r'code \-X\+1', False))
        self.assertEqual((hybrid_version, hybrid['queryType'], len(hybrid['vectorQueries'])), ('2026-10-01', 'semantic', 1))
        self.assertTrue(all("acl eq 'group:platform'" in body['filter'] for _, body in searches))
        with patch.dict(hit, acl='group:other'), self.assertRaisesRegex(ingestion.IngestionError, 'unverified_reference'):
            await index.search(scope, 'code', method='keyword', **query)

        with patch.dict(usage, usage=13):
            self.assertFalse(await graphs.start_entity(scope, authorize=authorize))
        self.assertTrue(await graphs.start_entity(scope, authorize=authorize))
        blob = definitions[f"/knowledgesources('{scope.name}-entity')"]['azureBlobParameters']
        self.assertEqual((blob['containerName'], blob['folderPath']), ('graphs', scope.name))
        with patch.dict(status, currentSynchronizationState=dict(startTime='now')):
            self.assertIsNone(await graphs.finish_entity(scope, 30, authorize=authorize))
        with self.assertRaisesRegex(ingestion.IngestionError, 'entity_extraction_failed'):
            await graphs.finish_entity(scope, 31, authorize=authorize)
        self.assertEqual(await graphs.finish_entity(scope, 30, authorize=authorize), 'made-graph')
        repeated = dict(lastSynchronizationState=dict(endTime='next day', itemsUpdatesFailed=0, itemsUpdatesProcessed=0),
                        statistics=dict(totalSynchronization=2, averageItemsProcessedPerSynchronization=15))
        with patch.dict(status, repeated):
            self.assertEqual(await graphs.finish_entity(scope, 30, authorize=authorize), 'made-graph')
        found = await graphs.entities(scope, 'made-graph', records, ['Agent Subnet', 'a+b OR *'], authorize=authorize)
        self.assertEqual(found, [records[0]['id']])
        self.assertEqual([body['search'] for body in lookups], ['a b or', 'agent* subnet*', '*'])
        self.assertIn("search.in(subject_id, 'a|b', '|')", lookups[-1]['filter'])
        self.assertEqual(await graphs.entities(scope, 'made-graph', records, ['missing'], authorize=authorize), [])
        self.assertEqual(await graphs.entities(scope, 'made-graph', records, [], authorize=authorize), [])
        chunk['blob_url'] = blob_url.replace(scope.name, 'fde-other')
        with self.assertRaisesRegex(ingestion.IngestionError, 'unverified_graph_reference'):
            await graphs.entities(scope, 'made-graph', records, ['Agent'], authorize=authorize)
        await graphs.retire_entity(scope)
        await index.retire(scope)
        await graphs.retire_topics(scope)
        self.assertFalse(definitions)

    async def test_model_backed_single_source_and_drift(self):
        import httpx
        from fde.foundry_index import FoundryIndex
        from fde.indexing import Scope

        scope = Scope('tenant:api', 'plans', 3, 'group:platform')
        other = Scope('tenant:api', 'different', 3, 'group:platform')
        self.assertNotEqual(scope.name, other.name)
        definitions, retrieved = {}, []
        record = dict(id='chunk1', source='plans', acl=scope.acl, version=3, scope=scope.name, content='Synthetic policy')
        fields = record.copy()

        def handle(request):
            self.assertEqual(request.url.params['api-version'], '2026-10-01')
            path = request.url.path
            self.assertNotIn(other.name, path)
            body = json.loads(request.content) if request.content else None
            if path.endswith('/retrieve'):
                self.assertEqual(request.headers['authorization'], 'Bearer read')
                self.assertNotIn('x-ms-query-source-authorization', request.headers)
                retrieved.append(body)
                return httpx.Response(200, json=dict(activity=[dict(type='modelQueryPlanning', id=0),
                    dict(type='searchIndex', id=1, knowledgeSourceName=scope.name)], references=[dict(
                    activitySource=1, type='searchIndex', docKey='chunk1', sourceData=fields)]))
            if path.endswith('/docs/search.index'):
                self.assertEqual(request.headers['authorization'], 'Bearer write')
                self.assertEqual(body['value'][0]['vector'], [0.2, 0.3])
                return httpx.Response(200, json=dict(value=[dict(key='chunk1', status=True, statusCode=201)]))
            self.assertEqual(request.headers['authorization'], 'Bearer config')
            if request.method == 'PUT':
                self.assertEqual(request.headers['if-none-match'], '*')
                definitions[path] = body
                return httpx.Response(201, json=body)
            return httpx.Response(200, json=definitions[path]) if path in definitions else httpx.Response(404)

        def credential(label):
            return SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token=label)))

        embed = AsyncMock()
        embed.create.return_value.data = [SimpleNamespace(index=0, embedding=[0.2, 0.3])]
        index = FoundryIndex('example-search', 'example-model', configuration=credential('config'),
                             writer=credential('write'), reader=credential('read'), embeddings=embed,
                             transport=httpx.MockTransport(handle), dimensions=2)
        self.addAsyncCleanup(index.close)
        self.assertEqual(await index.publish(scope, [record]), 1)
        self.assertEqual(await index.publish(scope, [record]), 1)
        embed.create.assert_awaited_once()
        with self.assertRaisesRegex(ingestion.IngestionError, 'incomplete_embeddings'):
            await index.vectorize([dict(record, vector=[float('nan'), 0.2])])
        with self.assertRaisesRegex(ingestion.IngestionError, 'invalid_scope'):
            await index.publish(other, [record])
        query = dict(acl=scope.acl, source=scope.source)
        denied = AsyncMock(side_effect=ingestion.IngestionError('source_access_required'))
        with self.assertRaisesRegex(ingestion.IngestionError, 'source_access_required'):
            await index.retrieve(scope, 'Do not send', authorize=denied, **query)
        denied.assert_awaited_once()
        self.assertFalse(retrieved)
        with patch.object(index, 'offline', False), self.assertRaisesRegex(ingestion.IngestionError, 'source_access_required'):
            await index.retrieve(scope, 'Missing permission check', **query)
        self.assertFalse(retrieved)
        self.assertEqual(await index.retrieve(scope, 'Retention?', **query), ['chunk1'])
        self.assertEqual(retrieved[0]['retrievalReasoningEffort'], dict(kind='medium'))
        self.assertEqual(retrieved[0]['outputMode'], 'extractiveData')
        params, = retrieved[0]['knowledgeSourceParams']
        self.assertIn("acl eq 'group:platform'", params['filterAddOn'])
        self.assertTrue(params['includeReferenceSourceData'] and params['failOnError'])
        fields['source'] = other.source
        with self.assertRaisesRegex(ingestion.IngestionError, 'unverified_reference'):
            await index.retrieve(scope, 'Retention?', **query)
        await index.inspect_binding(scope)
        for kind, expected in index.definitions(scope):
            path = f"/{kind}('{scope.name}')"
            with patch.dict(definitions, {path:dict(expected, name=other.name)}), self.assertRaisesRegex(
                    ingestion.IngestionError, 'search_binding_changed'):
                await index.inspect_binding(scope)
            with patch.dict(definitions):
                del definitions[path]
                with self.assertRaisesRegex(ingestion.IngestionError, 'search_binding_changed'):
                    await index.inspect_binding(scope)
                self.assertNotIn(path, definitions)
        definitions[f"/knowledgebases('{scope.name}')"]['knowledgeSources'].append(dict(name='extra'))
        with self.assertRaisesRegex(ingestion.IngestionError, 'search_binding_changed'):
            await index.retrieve(scope, 'Never send this', **query)
        self.assertEqual(len(retrieved), 2)


class LibraryAnalysis(unittest.IsolatedAsyncioTestCase):
    async def test_local_scanner_stdin_and_fail_closed_verdicts(self):
        for binary in ('clamscan', '/example/other'):
            with self.assertRaises(ValueError):
                ingestion.clamav_scanner(binary)
        with patch('fde.ingestion.shutil.which', return_value='/example/clamscan'):
            scanner = ingestion.clamav_scanner('/example/clamscan')
        for code, outcome in [(0, None), (1, 'scan_not_cleared'), (2, 'scan_failed'), (-9, 'scan_failed')]:
            process = SimpleNamespace(communicate=AsyncMock(), returncode=code)
            with patch('asyncio.create_subprocess_exec', return_value=process) as start:
                if outcome:
                    with self.assertRaisesRegex(ingestion.IngestionError, outcome):
                        await ingestion.screen_file('Private/path.png', PNG, scanner)
                else:
                    self.assertEqual(await ingestion.screen_file('Private/path.png', PNG, scanner), ('image/png', None))
                args, options = start.await_args
                self.assertEqual((args[0], args[-1]), ('/example/clamscan', '-'))
                self.assertNotIn('Private', str(args))
                self.assertIn('--alert-exceeds-max=yes', args)
                self.assertIn('--fail-if-cvd-older-than=2', args)
                self.assertEqual(options['env'], {'LC_ALL': 'C'})
                self.assertEqual(options['stdout'], asyncio.subprocess.DEVNULL)
                self.assertEqual(options['stderr'], asyncio.subprocess.DEVNULL)
                process.communicate.assert_awaited_once_with(PNG)
        process = SimpleNamespace(communicate=AsyncMock(side_effect=asyncio.CancelledError), returncode=None,
                                  kill=Mock(), wait=AsyncMock())
        with patch('asyncio.create_subprocess_exec', return_value=process), self.assertRaises(asyncio.CancelledError):
            await scanner(PNG)
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()

    def setUp(self):
        settings = installation_settings(str(uuid4()), str(uuid4()), 'Group')
        settings.update(FDE_ANALYSIS_DEPLOYMENT='gpt-5.4-mini', FDE_EMBEDDING_DEPLOYMENT='text-embedding-3-large')
        self.enterContext(patch.dict(os.environ, settings, clear=True))
        self.client = AsyncMock()
        self.client.get_analyzer.side_effect = lambda name: SimpleNamespace(as_dict=lambda: analyzer_definition(name))
        self.client.get_defaults.return_value = SimpleNamespace(model_deployments=DEFAULTS)
        self.scan = AsyncMock(return_value=True)
        self.library = ingestion.LibraryAnalyzer(self.client, scan=self.scan)

    def result(self, contents, **overrides):
        record = dict(analyzerId='prebuilt-documentSearch', apiVersion='2025-11-01', contents=contents)
        self.client.begin_analyze_binary.return_value.result.return_value = SimpleNamespace(
            as_dict=lambda: {**record, **overrides})

    async def test_only_cleared_current_bytes_reach_the_analyzer(self):
        entry = dict(state='Cleared', version=3, original=PNG, size=len(PNG), digest=hashlib.sha256(PNG).hexdigest(),
                     path='Plans/room.png', image_kind='photo')
        for change in (dict(state='Pending'), dict(state='Quarantined'), dict(state='Rejected'), dict(version=2),
                       dict(original=None), dict(size=0), dict(original=PNG[:-1] + b'x')):
            with self.assertRaises(ingestion.IngestionError):
                await ingestion.analyze_cleared(self.library, {**entry, **change}, tenant=self.library.tenant, version=3)
        with self.assertRaises(ingestion.IngestionError):
            await ingestion.analyze_cleared(self.library, entry, tenant=str(uuid4()), version=3)
        self.scan.assert_not_awaited()
        self.client.begin_analyze_binary.assert_not_awaited()
        self.result([dict(kind='document', markdown='Synthetic room')], analyzerId=ingestion.IMAGE_SEARCH)
        result = await ingestion.analyze_cleared(self.library, entry, tenant=self.library.tenant, version=3)
        self.assertEqual((result.path, result.digest, result.analyzer), (entry['path'], entry['digest'], ingestion.IMAGE_SEARCH))

    async def test_full_documents_preserve_evidence(self):
        markdown = '# Plan\n' + 'Synthetic data. ' * 8000 + 'Last row'
        contents = [dict(kind='document', startPageNumber=1, endPageNumber=1, markdown=markdown,
                         tables=[dict(rowCount=1, columnCount=1, cells=[dict(content='Last row', rowIndex=0, columnIndex=0)])],
                         fields={'Summary': dict(type='string', valueString='Generated summary')})]
        self.result(contents)
        office_type = 'application/vnd.openxmlformats-officedocument.'
        for path, data, media_type in [
            ('plans/network.pdf', pdf(), 'application/pdf'),
            ('policy.DOCX', office('word/document.xml'), office_type + 'wordprocessingml.document'),
            ('capacity.xlsx', office('xl/workbook.xml'), office_type + 'spreadsheetml.sheet'),
            ('design.pptx', office('ppt/presentation.xml'), office_type + 'presentationml.presentation'),
            ('portal.png', PNG, 'image/png'),
            ('scan.jpeg', b'\xff\xd8\xffsynthetic', 'image/jpeg'),
        ]:
            with self.subTest(path=path):
                self.client.reset_mock()
                result = await self.library.analyze(path, data)
                self.client.begin_analyze_binary.assert_awaited_once_with('prebuilt-documentSearch', data,
                    content_type=media_type, processing_location='geography')
                self.assertEqual(result.path, path)
                self.assertEqual(result.contents, contents)
                self.assertNotIn('Last row', repr(result))
                self.assertNotIn(path, repr(result))

    async def test_png_analysis_repairs_only_metadata_preserving_original_digest(self):
        import struct
        import zlib

        def chunk(kind, data):
            return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

        header = PNG[:8] + chunk(b'IHDR', struct.pack('>IIBBBBB', 50, 50, 8, 2, 0, 0, 0))
        metadata = chunk(b'zTXt', b'note\0\0' + zlib.compress(b'Sample'))
        prefix = header + metadata[:-1] + bytes([metadata[-1] ^ 1])
        rows = bytes(151 * 50)
        pixels = chunk(b'IDAT', zlib.compress(rows))
        end = chunk(b'IEND', b'')
        damaged = prefix + pixels + end[:4]
        self.result([dict(kind='document', markdown='Recovered diagram')])
        result = await self.library.analyze('diagram.png', damaged)
        self.scan.assert_awaited_once_with(damaged)
        self.assertEqual(result.digest, hashlib.sha256(damaged).hexdigest())
        self.assertEqual(self.client.begin_analyze_binary.await_args.args[1], header + pixels + end)
        for original in (header + metadata + pixels + end, damaged[:-6], prefix + pixels + b'junk',
                 prefix + pixels[:-1] + bytes([pixels[-1] ^ 1]) + end[:4],
                         prefix + chunk(b'IDAT', zlib.compress(rows[:-1])) + end[:4],
                         prefix + chunk(b'IDAT', zlib.compress(b'\x05' + rows[1:])) + end[:4],
                         prefix + chunk(b'IDAT', zlib.compress(rows * 2)) + end[:4]):
            self.assertIs(ingestion.png_analysis_copy(original), original)

    async def test_photo_summary_does_not_require_ocr(self):
        contents = [dict(kind='document', fields={'Summary': dict(type='string', valueString='Test photo')})]
        self.result(contents, analyzerId='prebuilt-imageSearch')
        photo = await self.library.analyze('photo.png', PNG, image_kind='photo')
        self.assertEqual(photo.contents, contents)
        self.client.begin_analyze_binary.assert_awaited_once_with('prebuilt-imageSearch', PNG,
            content_type='image/png', processing_location='geography')

    async def test_model_preflight_stops_before_upload(self):
        for overrides, defaults in [({}, {}), ({}, {**DEFAULTS, MODELS['completion']: 'unapproved'}),
                                    ({'status': 'creating'}, DEFAULTS), ({'models': {}}, DEFAULTS),
                                    ({'models': {'completion': MODELS['completion']}}, DEFAULTS),
                                    ({'models': dict(MODELS, embedding='unexpected')}, dict(DEFAULTS, unexpected='text-embedding-3-large')),
                                    ({'supportedModels': {'completion': ['other-model']}}, DEFAULTS)]:
            record = {**analyzer_definition(ingestion.DOCUMENT_SEARCH), **overrides}
            self.client.get_analyzer.side_effect = None
            self.client.get_analyzer.return_value = SimpleNamespace(as_dict=lambda: record)
            self.client.get_defaults.return_value = SimpleNamespace(model_deployments=defaults)
            with self.assertRaises(ingestion.IngestionError):
                await self.library.analyze('portal.png', PNG)
        self.client.begin_analyze_binary.assert_not_awaited()

    async def test_no_analysis_without_valid_input_and_clean_scan(self):
        for path, data in [('../photo.png', PNG), ('/photo.png', PNG), ('bad\\photo.png', PNG), ('empty.pdf', b''),
                           ('photo.jpg', PNG), ('recording.wav', b'audio'), ('meeting.mp4', b'video'),
                           ('wrong.docx', office('xl/workbook.xml')), ('macros.xlsx', office('xl/workbook.xml', macro=True)),
                           ('protected.pdf', pdf(protected=True)), ('broken.xlsx', b'PK')]:
            with self.subTest(path=path), self.assertRaises(ingestion.IngestionError):
                await self.library.analyze(path, data)
        with self.assertRaisesRegex(ingestion.IngestionError, 'invalid_image_kind'):
            await self.library.analyze('plan.pdf', pdf(), image_kind='photo')
        for verdict in (False, None, 'pending'):
            self.scan.return_value = verdict
            with self.assertRaisesRegex(ingestion.IngestionError, 'scan_not_cleared'):
                await self.library.analyze('portal.png', PNG)
        self.scan.side_effect = RuntimeError('private scanner details')
        with patch.object(ingestion, 'inspect_file') as parse:
            with self.assertRaisesRegex(ingestion.IngestionError, '^scan_failed$'):
                await self.library.analyze('plan.pdf', pdf())
            parse.assert_not_called()
        self.client.begin_analyze_binary.assert_not_awaited()

    async def test_missing_pdf_pages_block_unverified_analysis(self):
        data = pdf(pages=3)
        parts = [dict(kind='document', markdown='Page content', startPageNumber=page, endPageNumber=page)
                 for page in (1, 2, 3)]
        self.result([parts[0], parts[2]])
        with self.assertRaisesRegex(ingestion.IngestionError, 'incomplete_analysis'):
            await self.library.analyze('plan.pdf', data)
        self.result(parts)
        complete = await self.library.analyze('plan.pdf', data)
        self.assertEqual(complete.tenant, self.library.tenant)
        self.assertEqual(complete.contents, parts)

    async def test_partial_or_wrong_results_are_not_usable(self):
        part = dict(kind='document', markdown='First section')
        for contents, settings in [([], {}), ([part, dict(kind='document', markdown=' ')], {}),
                                   ([part], dict(warnings=[dict(code='Truncated', message='private detail')])),
                                   ([part], dict(analyzerId='prebuilt-layout')), ([part], dict(apiVersion='unrecognized'))]:
            self.result(contents, **settings)
            with self.assertRaises(ingestion.IngestionError) as failed:
                await self.library.analyze('portal.png', PNG)
            self.assertNotIn('private detail', str(failed.exception))

    async def test_content_understanding_failure_codes(self):
        for status, body, expected in [
            (200, {'status':'Failed', 'error':{'code':'InternalServerError', 'innererror':{'code':'RateLimitExceeded'}}}, 'analysis_throttled'),
            (429, {}, 'analysis_poll_throttled'), (400, {}, 'analysis_rejected'), (503, {}, 'analysis_unavailable'),
            (200, {'status':'Failed', 'error':{'message':'private text 429'}}, 'analysis_failed')]:
            failure = HttpResponseError('private detail')
            failure.status_code = status
            failure.response = SimpleNamespace(headers={'Retry-After':'30'}, json=lambda:body)
            self.client.begin_analyze_binary.return_value.result.side_effect = failure
            with self.assertRaisesRegex(ingestion.IngestionError, '^'+expected+'$') as raised:
                await self.library.analyze('portal.png', PNG)
            self.assertEqual(isinstance(raised.exception, ingestion.AnalysisThrottled), expected == 'analysis_throttled')
        self.assertEqual(self.client.begin_analyze_binary.await_count, 5)

    async def test_provider_errors_do_not_leak_or_retry(self):
        denied = HttpResponseError('private detail')
        denied.status_code = 403
        self.client.begin_analyze_binary.return_value.result.side_effect = denied
        with self.assertRaisesRegex(ingestion.IngestionError, '^analysis_access$'):
            await self.library.analyze('portal.png', PNG)
        self.client.begin_analyze_binary.assert_awaited_once()

    async def test_sdk_submits_binary_then_polls_for_results(self):
        try:
            from azure.ai.contentunderstanding.aio import ContentUnderstandingClient
        except ModuleNotFoundError as error:
            if error.name not in ('azure.ai', 'azure.ai.contentunderstanding'):
                raise
            self.skipTest('Requires the hosted Content Understanding SDK')
        from azure.core.credentials import AccessToken
        from azure.core.pipeline.transport import AsyncHttpTransport
        from azure.core.rest import AsyncHttpResponse
        from azure.core.utils import CaseInsensitiveDict

        endpoint = 'https://fixture.services.ai.azure.com'
        operation = '/contentunderstanding/analyzerResults/' + str(uuid4())
        location = endpoint + operation + '?api-version=2025-11-01'
        data = pdf()
        requests = []

        async def send(request, **options):
            url = urlsplit(request.url)
            requests.append((request.method, url.path))
            self.assertEqual(parse_qs(url.query)['api-version'], ['2025-11-01'])
            headers = CaseInsensitiveDict({'Content-Type': 'application/json', 'Retry-After': '0'})
            if request.method == 'POST':
                self.assertEqual(request.content, data)
                self.assertEqual(request.headers['Content-Type'], 'application/pdf')
                self.assertEqual(parse_qs(url.query)['processingLocation'], ['geography'])
                headers['Operation-Location'] = location
                content = {'status': 'NotStarted'}
            elif url.path == '/contentunderstanding/analyzers/prebuilt-documentSearch':
                content = analyzer_definition(ingestion.DOCUMENT_SEARCH)
            elif url.path == '/contentunderstanding/defaults':
                content = {'modelDeployments': DEFAULTS}
            else:
                content = dict(status='Succeeded', result=dict(analyzerId='prebuilt-documentSearch',
                    apiVersion='2025-11-01', contents=[dict(kind='document', markdown='Synthetic evidence',
                                                         startPageNumber=1, endPageNumber=1)]))
            response = Mock(spec=AsyncHttpResponse, request=request, headers=headers,
                            status_code=202 if request.method == 'POST' else 200,
                            content=json.dumps(content).encode(), content_type='application/json')
            response.json.return_value = content
            response.text.return_value = json.dumps(content)
            return response

        transport = AsyncMock(spec=AsyncHttpTransport)
        transport.send.side_effect = send
        credential = SimpleNamespace(get_token=AsyncMock(return_value=AccessToken('fixture', int(time.time()) + 3600)))
        async with ContentUnderstandingClient(endpoint, credential, transport=transport, polling_interval=0,
                                              api_version='2025-11-01', retry_total=0) as client:
            result = await ingestion.LibraryAnalyzer(client, scan=self.scan).analyze('plan.pdf', data)
        self.assertEqual(requests, [('GET', '/contentunderstanding/analyzers/prebuilt-documentSearch'),
                        ('GET', '/contentunderstanding/defaults'),
                        ('POST', '/contentunderstanding/analyzers/prebuilt-documentSearch:analyzeBinary'),
                        ('GET', operation)])
        self.assertEqual(result.contents[0]['markdown'], 'Synthetic evidence')