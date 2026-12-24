"""Offline contracts for the web gateway, private jobs and hosted telemetry."""

import asyncio
import base64
import io
import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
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

    def test_only_design_progress_extends_job_lease(self):
        now = 10
        jobs = self.storage.BlobJobs('fixture', None, clock=lambda: now)
        job = jobs.submit('owner', 'key', dict(question='Azure?', public_metered=True))
        _, ticket, _ = jobs.claim()
        jobs.record(job, dict(type='progress', step='design'))
        jobs.checkpoint(job, {'MS1': 'evidence'})
        now += 670
        self.assertIsNone(jobs.claim())
        self.assertEqual(jobs.read('owner', job)['status'], 'running')
        self.assertEqual(jobs.load(**ticket)[0]['question'], 'Azure?')
        now += self.storage.JOB_SECONDS - self.storage.STANDARD_SECONDS
        self.assertIsNone(jobs.claim())
        self.assertEqual(jobs.read('owner', job)['status'], 'paused')

    async def test_design_resume_uses_saved_passages_and_rejects_unavailable_summary_ref(self):
        from research import agent

        @asynccontextmanager
        async def session(client):
            yield SimpleNamespace()

        async def complete(model, inputs, tools, final, limit, trace, progress, timing, prompt, **kwargs):
            self.assertTrue(final)
            self.assertFalse(tools)
            stage = timing['phase']
            self.assertEqual('synthetic-layout' in str(inputs), stage in ('intake', 'audit'))
            if stage == 'intake':
                data = dict(requirements=[dict(domain='Data', need='Retain the archive.', kind='constraint',
                                               source='File 1', lookup='Azure Storage retention')])
            elif stage == 'decisions':
                self.assertIn('Verified rule.', str(inputs))
                data = dict(decisions={'R1': dict(choice='Preserve data.', verify='Restore.', status='proposed',
                                                  depends_on=[], evidence=['MS1:P1'])})
            elif stage == 'audit':
                data = dict(checks={'R1': dict(issue='', lookup='', invalidates=False)}, omissions=[])
            else:
                self.assertEqual(stage, 'synthesis')
                data = 'Unsupported claim [MS1:P9].'
            message = SimpleNamespace(type='message', role='assistant', status='completed')
            return SimpleNamespace(output=[message], output_text=json.dumps(data)), 20

        self.enterContext(patch.object(agent.solo, 'check_access'))
        self.enterContext(patch.object(agent.learn, 'document_session', session))
        self.enterContext(patch.object(agent.learn, 'discover_tools', new=AsyncMock(return_value=tuple(agent.learn.DOC_TOOLS))))
        self.enterContext(patch.object(agent, 'complete', complete))
        scope = self.enterContext(patch.object(agent, 'check_scope', new=AsyncMock(return_value=(True, 10))))
        source = dict(title='Retention', url=agent.learn.BASE + 'azure/example', quote='Verified rule.')
        layout = AsyncMock(return_value=([dict(type='input_text', text='synthetic-layout')],
                                         [dict(file=1, tables=1, pages=3, partial=True)]))
        job = SimpleNamespace(seconds=1500, layout=layout, checkpoint=AsyncMock(),
                              evidence=dict(kind='design', passages={'MS1:P1': source}))
        answer = await agent.run(None, 'Design Azure storage.', focused=True, job=job,
                                 attachment=[dict(type='input_file', file_data='fixture')])
        scope.assert_awaited_once()
        job.checkpoint.assert_not_awaited()
        self.assertEqual(answer['depth'], 'design')
        self.assertFalse(answer['design']['review_complete'])
        self.assertEqual(answer['design']['stopped'], 'summary evidence mismatch')
        self.assertEqual(answer['usage']['tools'], 0)
        self.assertTrue(answer['text'].startswith('**Partial PDF coverage.**'))
        self.assertNotIn('Unsupported claim', str(answer))
        self.assertEqual(answer['citations'], {'MS1:P1': source})

    async def test_site(self):
        host = 'example.azurewebsites.net'
        url = 'https://fixture.services.ai.azure.com/api/projects/test/agents/fde-background-pilot/endpoint/protocols/invocations?api-version=v1'
        settings = dict(WEBSITE_HOSTNAME=host, FDE_AUTH_MODE='public', FDE_MANAGED_IDENTITY='1',
                        FDE_RUN_LIVE='1', FDE_SCOPES='chat', OTEL_SDK_DISABLED='true', FDE_PUBLIC_DAILY_TURNS='1',
                        FDE_IDENTITY_CLIENT_ID='fixture', FDE_JOB_ACCOUNT='fixture', FDE_HOSTED_ENDPOINT=url)
        self.enterContext(patch.dict(os.environ, settings, clear=True))
        os.environ['FDE_TRACE_PUBLIC_TURNS'] = '1'
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(app.app_service, 'USAGE', Path(temporary)))
        jobs = self.storage.BlobJobs('fixture', None)
        payload = dict(public_metered=True, question='What is Azure Storage?', trace_notice='public-turn-v1')
        called = asyncio.Event()

        async def research(instance, ticket, checkpoint, publish):
            self.assertEqual(instance.endpoint, url)
            self.assertEqual(jobs.load(**ticket), (payload, None))
            await publish(dict(type='checkpoint', evidence={'MS1': 'private'}))
            called.set()
            return dict(type='result', text='Synthetic answer')

        self.enterContext(patch('pilot.remote.RemoteResearch.__call__', research))
        with patch.dict(os.environ, FDE_ENABLE_KNOWLEDGE='1'):
            with self.assertRaisesRegex(RuntimeError, 'separate enterprise'):
                app.create_app()
        gateway = app.create_app()
        headers = {'X-FDE': 'workspace', 'Origin': 'https://' + host, 'X-FDE-Pilot': uuid4().hex, 'Idempotency-Key': uuid4().hex}
        async with gateway.router.lifespan_context(gateway), httpx.AsyncClient(base_url='https://' + host,
                transport=httpx.ASGITransport(app=gateway), headers=headers) as browser, asyncio.timeout(5):
            self.assertFalse((await browser.get('/api/solo')).json()['offline'])
            self.assertEqual((await browser.get('/api/solo')).json()['trace_notice'], payload['trace_notice'])
            self.assertEqual((await browser.get('/api/knowledge/sources')).status_code, 404)
            self.assertEqual((await browser.get('/api/knowledge')).status_code, 404)
            self.assertEqual((await browser.get('/api/knowledge/available')).status_code, 404)
            self.assertEqual((await browser.get('/api/knowledge/search-capacity')).status_code, 404)
            self.assertEqual((await browser.get('/api/chat')).status_code, 404)
            self.assertEqual((await browser.post('/api/chat/turns', json={})).status_code, 404)
            self.assertEqual((await browser.post('/api/preview/examples', json={})).status_code, 404)
            self.assertEqual((await browser.put('/api/knowledge/policy', json={})).status_code, 404)
            self.assertEqual((await browser.post('/api/knowledge/sources', json={})).status_code, 404)
            for path in ('resolve', 'requests', 'requests/demo/dismiss', 'demo/draft'):
                self.assertEqual((await browser.post('/api/knowledge/locations/'+path, json={})).status_code, 404)
            upload = f'/api/knowledge/sources/{uuid4().hex}/files/0'
            self.assertEqual((await browser.put(upload + '?revision=1', content=b'synthetic')).status_code, 404)
            self.assertEqual((await browser.post(upload + '/scan', json=dict(revision=1))).status_code, 404)
            for extra in [dict(enableKnowledge=True), dict(source_ids=['private-library'])]:
                self.assertEqual((await browser.post(app.JOBS, json={**payload, **extra})).status_code, 422)
            self.assertFalse(self.container.objects)
            self.assertEqual((await browser.post(app.JOBS, json=dict(question='Azure?', public_metered=True))).status_code, 409)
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
        response = SimpleNamespace(status='completed', model='example', usage=SimpleNamespace(input_tokens=41, output_tokens=7))
        streaming = AsyncMock()
        streaming.__aenter__.return_value.__aiter__.return_value = [
            SimpleNamespace(type='response.output_text.delta', delta='private_draft'),
            SimpleNamespace(type='response.completed', response=SimpleNamespace(status='completed', model='example',
                            usage=SimpleNamespace(input_tokens=105, output_tokens=19)))]
        client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(side_effect=[response, streaming])), close=AsyncMock())
        payload = dict(question='Azure storage private_prompt?', public_metered=True)
        jobs = self.storage.BlobJobs('fixture', None)
        jobs.submit('user', 'request', payload)
        _, ticket, _ = jobs.claim()

        async def run(research, data, checkpoint, publish):
            await publish(dict(type='progress', step='lead'))
            await research.model.client.responses.create(input=data['question'])
            async with await research.model.client.responses.create(input='private_internal', stream=True) as stream:
                async for event in stream:
                    self.assertEqual(len(export.get_finished_spans()), 1)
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
            first, last, root = export.get_finished_spans()
            for child, inputs, outputs in ((first, 41, 7), (last, 105, 19)):
                self.assertEqual(child.parent.span_id, root.context.span_id)
                self.assertEqual(child.attributes['gen_ai.operation.name'], 'chat')
                self.assertEqual(child.attributes['gen_ai.usage.input_tokens'], inputs)
                self.assertEqual(child.attributes['gen_ai.usage.output_tokens'], outputs)
                self.assertTrue(child.status.is_ok)
            self.assertEqual(result['trace_id'], format(root.context.trace_id, '032x'))
            for excluded in ('private_', ticket['ticket'], ticket['job']):
                self.assertNotIn(excluded, root.to_json() + first.to_json() + last.to_json())

            os.environ['FDE_TRACE_PUBLIC_TURNS'] = '1'
            turn = dict(question='Which Azure role?', trace_notice='public-turn-v1', attachments=['hidden_file'],
                        context=['hidden_history'], skill_edits={'test': 'hidden_edit'})
            answer = dict(text='Storage Blob Data Reader.', activity=['hidden_tools'])
            with provider.get_tracer('test').start_as_current_span('invoke_agent') as span:
                with patch.dict(os.environ, FDE_ENABLE_KNOWLEDGE='1'):
                    worker.record_turn(span, turn, answer)
                    self.assertNotIn('gen_ai.input.messages', span.attributes)
                    self.assertNotIn('gen_ai.output.messages', span.attributes)
                    with self.assertRaisesRegex(RuntimeError, 'separate enterprise'):
                        worker.create_worker()
                worker.record_turn(span, payload, answer)
                worker.record_turn(span, turn, dict(answer, out_of_scope=True))
                worker.record_turn(span, turn, dict(text='secret=hidden_value'))
                self.assertNotIn('gen_ai.input.messages', span.attributes)
                worker.record_turn(span, turn, answer)
                for field, role, text in [('input', 'user', turn['question']), ('output', 'assistant', answer['text'])]:
                    message, = json.loads(span.attributes[f'gen_ai.{field}.messages'])
                    self.assertEqual(message['role'], role)
                    self.assertEqual(message['parts'], [{'type': 'text', 'content': text}])
                self.assertNotIn('hidden_', str(span.attributes))
                self.assertLessEqual(len(worker.trace_message('assistant', 'abc\n' * 9000).encode()), 8100)


class DocumentLayout(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            from azure.ai.contentunderstanding.models import AnalysisResult
            from pypdf import PdfWriter
            from pilot import documents
        except ModuleNotFoundError as error:
            if error.name not in ('azure.ai', 'azure.ai.contentunderstanding', 'pypdf'):
                raise
            self.skipTest('Requires the hosted document dependencies')
        self.documents = documents
        self.result = AnalysisResult
        self.writer = PdfWriter()
        self.writer.add_blank_page(width=400, height=500)

    def pdf(self):
        stream = io.BytesIO()
        self.writer.write(stream)
        encoded = base64.b64encode(stream.getvalue()).decode()
        return dict(type='input_file', file_data='data:application/pdf;base64,' + encoded)

    def table(self):
        cells = [dict(rowIndex=0, columnIndex=0, rowSpan=2, kind='stubHead', content='Workload'),
                 dict(rowIndex=0, columnIndex=1, columnSpan=2, kind='columnHeader', content='Peak'),
                 dict(rowIndex=1, columnIndex=1, kind='columnHeader', content='vCPU'),
                 dict(rowIndex=1, columnIndex=2, kind='columnHeader', content='Memory GiB')]
        for row in range(2, 1202):
            for column, value in enumerate(['KITE' if row == 1103 else 'fixture', str(row), '34']):
                cells.append(dict(rowIndex=row, columnIndex=column, content=value, source='D(7,0,0,1,1)'))
        table = dict(rowCount=1202, columnCount=3, cells=cells, span=dict(offset=56, length=100),
                     caption={'content': 'Compute plan'}, footnotes=[{'content': 'Excludes spare capacity'}])
        paragraphs = [dict(role='title', content='Regional plan', span=dict(offset=0, length=15)),
                      dict(role='sectionHeading', content='Production', span=dict(offset=17, length=13)),
                      dict(content='All counts per node.', span=dict(offset=31, length=20)),
                      dict(content='duplicated_cell', span=dict(offset=70, length=5))]
        return self.result(dict(contents=[dict(kind='document', startPageNumber=1, endPageNumber=7,
                                markdown='# Regional plan\n\n## Production\nAll counts per node.',
                                paragraphs=paragraphs, tables=[table])]))

    def test_large_table_keeps_late_rows_attached_to_schema(self):
        part, summary = self.documents.layout_context(self.table(), 'What is KITE memory?', 2, 7, 7600)
        self.assertTrue(summary['partial'])
        self.assertEqual(summary['rows'], 1200)
        self.assertLess(summary['included_rows'], 1200)
        self.assertLessEqual(len(part['text'].encode()), 7600)
        self.assertNotIn('duplicated_cell', part['text'])
        selected = next(json.loads(line) for line in part['text'].splitlines() if 'KITE' in line)
        self.assertEqual(selected['section'], ['Regional plan', 'Production'])
        self.assertEqual(selected['context'], 'All counts per node.')
        self.assertEqual(selected['caption'], 'Compute plan')
        self.assertEqual(selected['footnotes'], ['Excludes spare capacity'])
        top, bottom = selected['headers']
        self.assertEqual(top['cells'][1], dict(columnSpan=2, rowSpan=1, value='Peak', origin=[1, 2]))
        self.assertEqual(bottom['cells'][0]['rowSpan'], 2)
        self.assertEqual(bottom['cells'][2], 'Memory GiB')
        self.assertIn(dict(row=1104, page=7, cells=['KITE', '1103', '34']), selected['rows'])

    async def test_binary_analysis_preserves_order_and_sanitizes_failures(self):
        from azure.core.exceptions import HttpResponseError

        file = self.pdf()
        image = dict(type='input_image', image_url='data:image/png;base64,fixture')
        client = AsyncMock()
        client.begin_analyze_binary.return_value.result.return_value = self.table()
        parts, summaries = await self.documents.extract(client, [image, file], 'What is KITE memory?')
        client.begin_analyze_binary.assert_awaited_once_with('prebuilt-layout',
            base64.b64decode(file['file_data'].split(',')[1]), content_type='application/pdf')
        self.assertEqual(parts[0], image)
        self.assertEqual(parts[1]['type'], 'input_text')
        self.assertNotIn('file_data', str(parts))
        self.assertNotIn('KITE', str(summaries))
        self.assertEqual(summaries[0]['file'], 2)
        error = HttpResponseError('hidden_provider_message')
        error.status_code = 403
        client.begin_analyze_binary.side_effect = error
        with self.assertRaises(self.documents.ResponseFailure) as denied:
            await self.documents.extract(client, [file], 'Azure?')
        self.assertEqual(denied.exception.code, 'pdf_access')
        self.assertNotIn('hidden_provider_message', str(denied.exception))

    async def test_protected_batch_never_reaches_analyzer(self):
        client = AsyncMock()
        valid = self.pdf()
        self.writer.add_attachment('embedded.pdf', b'synthetic')
        with self.assertRaises(self.documents.ResponseFailure) as protected:
            await self.documents.extract(client, [valid, self.pdf()], 'Azure?')
        self.assertEqual(protected.exception.code, 'pdf_protected')
        client.begin_analyze_binary.assert_not_awaited()
        cover = self.result(dict(contents=[dict(kind='document', markdown='This PDF file is protected')]))
        with self.assertRaises(self.documents.ResponseFailure) as unreadable:
            self.documents.layout_context(cover, 'Azure?', 1, 1, 9000)
        self.assertEqual(unreadable.exception.code, 'pdf_protected')

    async def test_layout_after_scope_only_in_final_request(self):
        from research import agent

        @asynccontextmanager
        async def session(client):
            yield SimpleNamespace()

        layout = AsyncMock(return_value=([dict(type='input_text', text='synthetic_table_marker')],
                                         [dict(file=1, pages=2, tables=1, partial=True)]))
        job = SimpleNamespace(seconds=600, evidence=None, layout=layout)
        attachments = [dict(type='input_file', file_data='hidden_bytes')]
        self.enterContext(patch.object(agent.solo, 'check_access'))
        scope = self.enterContext(patch.object(agent, 'check_scope', new=AsyncMock(return_value=(False, 1))))
        rejected = await agent.run(None, 'Unrelated topic?', focused=True, attachment=attachments, job=job)
        self.assertTrue(rejected['out_of_scope'])
        layout.assert_not_awaited()
        scope.return_value = (True, 1)
        self.enterContext(patch.object(agent.learn, 'document_session', session))
        self.enterContext(patch.object(agent.learn, 'discover_tools', new=AsyncMock(return_value=tuple(agent.learn.DOC_TOOLS))))
        self.enterContext(patch.object(agent.solo_flexible, 'final_text', return_value='Synthetic Azure summary.'))
        model = AsyncMock(return_value=(SimpleNamespace(output=[]), 50))
        self.enterContext(patch.object(agent, 'complete', model))
        answer = await agent.run(None, 'Azure storage?', focused=True, attachment=attachments, job=job)
        self.assertTrue(answer['text'].startswith('**Partial PDF coverage.**'))
        layout.assert_awaited_once_with(attachments, 'Azure storage?')
        self.assertEqual(model.await_count, 2)
        for call in model.await_args_list:
            inputs, final = call.args[1], call.args[3]
            self.assertNotIn('hidden_bytes', str(inputs))
            self.assertEqual('synthetic_table_marker' in str(inputs), final)
        self.assertNotIn('synthetic_table_marker', str(answer))