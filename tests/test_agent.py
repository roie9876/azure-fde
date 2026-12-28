"""Offline contracts for the public research agent."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock


class ResearchAgent(unittest.IsolatedAsyncioTestCase):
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
            for earlier in ([], 'text', [dict(question='Q')], [dict(question='Q', answer='A', owner='x')],
                            [dict(question='See https://private.invalid/', answer='A')],
                            [dict(question='Q', answer='A')] * 4):
                reply = await local.post('/invocations', json={'public_question':question, 'earlier':earlier})
                self.assertEqual(reply.status_code, 422)
            run.assert_not_called()
            follow_up = enterprise.public_request({'public_question':'are you sure ?', 'earlier':[
                dict(question='what is the max UDR in azure subnet', answer='400 routes.')]})
            self.assertEqual(follow_up['context'][0]['question'], 'what is the max UDR in azure subnet')
            self.assertEqual(follow_up['context'][0]['answers'][0]['answer'], '400 routes.')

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
                self.assertEqual(run.await_args.args[0], dict(question=question, public_metered=True, include_topology=True, vendors=['azure']))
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
