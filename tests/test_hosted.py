"""Offline contracts for the web gateway, private jobs and hosted telemetry."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError

from pilot import app


class Container:
    def __init__(self):
        self.objects = {}

    def upload_blob(self, name, data, metadata, **options):
        previous = self.objects.get(name)
        if previous and not options.get('overwrite'):
            raise ResourceExistsError()
        if options.get('etag') != getattr(previous, 'etag', None):
            raise ResourceModifiedError()
        self.objects[name] = SimpleNamespace(name=name, etag=uuid4().hex, metadata=metadata, data=data)

    def download_blob(self, name):
        if name not in self.objects:
            raise ResourceNotFoundError()
        blob = self.objects[name]
        return SimpleNamespace(properties=blob, readall=lambda: blob.data)

    def delete_blob(self, name, **options):
        self.objects.pop(name, None)

    def list_blobs(self, name_starts_with, include):
        return [blob for name, blob in self.objects.items() if name.startswith(name_starts_with)]

    def close(self):
        pass


class Hosted(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            from pilot import storage
        except ModuleNotFoundError as error:
            if error.name not in ('azure.storage', 'azure.storage.blob'):
                raise
            self.skipTest('Requires the Blob SDK')
        self.storage = storage
        self.container = Container()
        self.enterContext(patch.object(storage, 'ContainerClient', return_value=self.container))

    def test_owner_resume_and_cancel(self):
        now = 10
        jobs = self.storage.BlobJobs('fixture', None, clock=lambda: now)
        payload = dict(question='Azure Storage?', public_metered=True)
        job = jobs.submit('owner', 'key', payload)
        self.assertEqual(jobs.submit('owner', 'key', payload), job)
        _, ticket, _ = jobs.claim()
        self.assertIsNone(jobs.claim())
        self.assertIsNone(jobs.cancel('another', job))
        self.assertEqual(jobs.load(**ticket), (payload, None))
        jobs.checkpoint(job, {'MS1': 'evidence'})
        now += 670
        self.assertIsNone(jobs.claim())
        self.assertEqual(jobs.read('owner', job), dict(id=job, status='paused', events=[]))
        jobs.resume('owner', job)
        _, resumed, _ = jobs.claim()
        self.assertRaises(ValueError, jobs.load, **ticket)
        self.assertEqual(jobs.load(**resumed), (payload, {'MS1': 'evidence'}))
        jobs.cancel('owner', job)
        self.assertFalse(jobs.record(job, dict(type='result')))
        self.assertEqual(len(self.container.objects), 1)
        now += 3600
        jobs.claim()
        self.assertFalse(self.container.objects)

    async def test_site(self):
        host = 'example.azurewebsites.net'
        url = 'https://fixture.services.ai.azure.com/api/projects/test/agents/fde-background-pilot/endpoint/protocols/invocations?api-version=v1'
        settings = dict(WEBSITE_HOSTNAME=host, FDE_AUTH_MODE='public', FDE_MANAGED_IDENTITY='1',
                        FDE_RUN_LIVE='1', FDE_SCOPES='chat', OTEL_SDK_DISABLED='true', FDE_PUBLIC_DAILY_TURNS='1',
                        FDE_IDENTITY_CLIENT_ID='fixture', FDE_JOB_ACCOUNT='fixture', FDE_HOSTED_ENDPOINT=url)
        self.enterContext(patch.dict(os.environ, settings, clear=True))
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(app.app_service, 'USAGE', Path(temporary)))
        jobs = self.storage.BlobJobs('fixture', None)
        payload = dict(public_metered=True, question='What is Azure Storage?')
        called = asyncio.Event()

        async def research(instance, ticket, checkpoint, publish):
            self.assertEqual(instance.endpoint, url)
            self.assertEqual(jobs.load(**ticket), (payload, None))
            await publish(dict(type='checkpoint', evidence={'MS1': 'private'}))
            called.set()
            return dict(type='result', text='Synthetic answer')

        self.enterContext(patch('pilot.remote.RemoteResearch.__call__', research))
        gateway = app.create_app()
        headers = {'X-FDE': 'workspace', 'Origin': 'https://' + host, 'X-FDE-Pilot': uuid4().hex, 'Idempotency-Key': uuid4().hex}
        async with gateway.router.lifespan_context(gateway), httpx.AsyncClient(base_url='https://' + host,
                transport=httpx.ASGITransport(app=gateway), headers=headers) as browser, asyncio.timeout(5):
            self.assertFalse((await browser.get('/api/solo')).json()['offline'])
            self.assertEqual((await browser.post('/api/solo', json=payload)).status_code, 405)
            self.assertEqual((await browser.post(app.JOBS, json=payload, headers={'origin': 'https://other.test'})).status_code, 403)
            response = (await browser.post(app.JOBS, json=payload)).raise_for_status()
            location = response.headers['location']
            self.assertEqual((await browser.post(app.JOBS, json=payload)).headers['location'], location)
            await called.wait()
            self.assertEqual((await browser.get(location, headers={'X-FDE-Pilot': uuid4().hex})).status_code, 404)
            state = (await browser.get(location)).json()
            while state['status'] == 'running':
                state = (await browser.get(location)).json()
            self.assertEqual(state['events'], [dict(type='result', text='Synthetic answer')])
            self.assertNotIn('private', str(self.container.objects))
            second = await browser.post(app.JOBS, json=payload, headers={'Idempotency-Key': uuid4().hex})
            self.assertEqual(second.status_code, 429)

    async def test_agent_transport_and_privacy(self):
        try:
            from hosted import worker
        except ModuleNotFoundError as error:
            if not error.name.startswith(('azure.ai', 'azure.keyvault', 'azure.monitor', 'opentelemetry')):
                raise
            self.skipTest('Requires the hosted dependencies')
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from pilot.remote import RemoteResearch

        settings = dict(FDE_AUTH_MODE='foundry-pilot', FDE_MANAGED_IDENTITY='1', FDE_RUN_LIVE='1', FDE_SCOPES='chat',
                        FDE_PILOT_LIVE='1', FOUNDRY_AGENT_NAME=worker.NAME, FOUNDRY_AGENT_ID='fixture',
                        OTEL_SDK_DISABLED='false', OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT='false',
                        FDE_TRACE_METADATA='1', FDE_PILOT_ACCOUNT='fixture', FDE_PILOT_DEPLOYMENT='example',
                        FDE_VAULT='fixture', FDE_JOB_ACCOUNT='fixture')
        self.enterContext(patch.dict(os.environ, settings, clear=True))
        export = InMemorySpanExporter()
        provider = worker.TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(export))
        client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock()), close=AsyncMock())
        payload = dict(question='Azure storage private_prompt?', public_metered=True)
        jobs = self.storage.BlobJobs('fixture', None)
        jobs.submit('user', 'request', payload)
        _, ticket, _ = jobs.claim()

        async def run(research, data, checkpoint, publish):
            await publish(dict(type='progress', step='lead'))
            await research.model.client.responses.create(input=data['question'])
            return dict(type='result', text='private_answer')

        self.enterContext(patch.object(worker, 'trace_provider', return_value=provider))
        self.enterContext(patch.object(worker, 'AsyncOpenAI', return_value=client))
        self.enterContext(patch.object(worker.Research, '__call__', run))
        server = worker.create_worker()
        endpoint = 'https://fixture.services.ai.azure.com/api/projects/test/agents/fde-background-pilot/endpoint/protocols/invocations?api-version=v1'
        token = SimpleNamespace(get_token=lambda scope: SimpleNamespace(token='private_fixture'))
        self.assertRaises(ValueError, RemoteResearch, endpoint.replace('azure.com', 'azure.com.invalid'), token)
        async with server.router.lifespan_context(server), httpx.AsyncClient(base_url='http://localhost',
                transport=httpx.ASGITransport(app=server)) as session:
            self.assertEqual((await session.post('/invocations', json=payload)).status_code, 422)

            async def invoke(request):
                self.assertEqual(request.headers['authorization'], 'Bearer private_fixture')
                self.assertEqual(json.loads(request.content), ticket)
                return await session.post('/invocations', json=ticket)

            progress = AsyncMock()
            result = await RemoteResearch(endpoint, token, transport=httpx.MockTransport(invoke))(ticket, None, progress)
            progress.assert_awaited_once_with(dict(type='progress', step='lead'))
            self.assertEqual(result['text'], 'private_answer')
            child, root = export.get_finished_spans()
            self.assertEqual(child.parent.span_id, root.context.span_id)
            self.assertEqual(result['trace_id'], format(root.context.trace_id, '032x'))
            for excluded in ('private_', ticket['ticket'], ticket['job']):
                self.assertNotIn(excluded, root.to_json() + child.to_json())