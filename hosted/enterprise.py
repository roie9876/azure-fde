"""Stateless public research for the Enterprise gateway. No library credentials or chat history."""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace

from azure.ai.agentserver.invocations import InvocationAgentServerHost
from azure.identity import ManagedIdentityCredential as MonitorIdentity
from azure.identity.aio import ManagedIdentityCredential, get_bearer_token_provider
from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from openai import AsyncOpenAI
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, StatusCode

from fde import vendors
from fde.runtime import ANSWER_MODELS, FOUNDRY_SCOPE, RESEARCH_PHASES, SourceError, public_question
from fde.skills import overlay
from research import focused, solo, topology
from research.solo_web import EnterpriseQuestion
from research.runner import JOB_SECONDS, Research, body, prepare


NAME = 'fde-enterprise-research'


def earlier_turns(turns):
    if (not isinstance(turns, list) or not 1 <= len(turns) <= 3
            or any(not isinstance(turn, dict) or turn.keys() != {'question', 'answer'}
                   or not all(isinstance(value, str) for value in turn.values())
                   or not 1 <= len(turn['question']) <= 4000 or len(turn['answer']) > 8000 for turn in turns)):
        raise ValueError('Expected up to three earlier public turns.')
    context = []
    for turn in turns:
        public_question(turn['question'])
        context += [item.model_dump() for item in focused.follow_up(turn['question'], dict(text=turn['answer']))]
    return context


def public_request(data):
    if (not isinstance(data, dict) or not {'public_question'} <= data.keys() <= {'public_question', 'earlier', 'skills', 'vendors'}
            or not isinstance(data['public_question'], str) or not 1 <= len(data['public_question'].strip()) <= 4000):
        raise ValueError('Expected one public question.')
    question = data['public_question'].strip()
    public_question(question)
    payload = dict(question=question, public_metered=True, include_topology=True)
    if 'earlier' in data:
        payload['context'] = earlier_turns(data['earlier'])
    if 'skills' in data:
        payload['skill_edits'] = {name: item.model_dump() if item else None for name, item in overlay(data['skills']).items()}
    payload['vendors'] = ['azure']
    if 'vendors' in data:
        if not isinstance(data['vendors'], list) or 'azure' not in data['vendors'] or not set(data['vendors']) <= vendors.PREFIXES.keys():
            raise ValueError('Unknown vendor.')
        payload['vendors'] = [vendor for vendor in vendors.PREFIXES if vendor in data['vendors']]
    prepare(payload, EnterpriseQuestion)
    return payload


def public_result(result):
    if result.get('type') == 'result' and result.get('out_of_scope') is True:
        return {'out_of_scope': True}
    if (result.get('type') != 'result' or result.get('unmatched') or result.get('out_of_scope')
            or not result.get('text')):
        raise ValueError('No verified public answer.')
    if result.get('depth') == 'quick' and result.get('citations') == {}:
        return dict(report=result['text'], passages=[], depth='quick')
    if not result.get('citations'):
        raise ValueError('Missing public references.')
    passages = []
    for ref, item in result['citations'].items():
        if (not vendors.is_source(ref, item['url'])
                or not item['quote'].strip() or not item['title'].strip()):
            raise ValueError('Unverified public reference.')
        passages.append(dict(ref=ref, title=item['title'], url=item['url'], quote=item['quote']))
    answer = dict(report=result['text'], passages=passages)
    if result.get('topology'):
        views = [result['topology'], *result.get('additional_views', [])]
        if len(views) > topology.DESIGN_VIEWS:
            raise ValueError('Too many diagram views.')
        answer['views'] = [topology.Topology.model_validate(view).public_view() for view in views]
    if result.get('topology_error') or result.get('design', {}).get('diagram') == 'unavailable':
        answer['topology_error'] = True
    return answer


def run_details(output, timeline):
    details = dict(depth=output.get('depth', 'standard'), timeline=timeline)
    if type(output.get('seconds')) in (int, float):
        details['seconds'] = output['seconds']
    for field in ('lead', 'reviewer', 'tools', 'tokens'):
        count = output.get('usage', {}).get(field)
        if type(count) is int and count >= 0:
            details[field] = count
    details['timings'] = [dict(stage=row['stage'], ms=row['ms']) for row in output.get('timings', [])
                          if isinstance(row, dict) and re.fullmatch('[a-z_]{1,40}', str(row.get('stage', '')))
                          and type(row.get('ms')) in (float, int)]
    details['skills'] = list(dict.fromkeys(step['skill'] for step in output.get('activity', [])
                                           if isinstance(step, dict) and isinstance(step.get('skill'), str)))[:24]
    return details


def monitor_provider(identity):
    provider = TracerProvider(resource=Resource({'service.name': NAME}))
    if os.getenv('APPLICATIONINSIGHTS_CONNECTION_STRING'):
        exporter = AzureMonitorTraceExporter(credential=identity, disable_offline_storage=True)
        provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=1000))
    return provider


def record_usage(span, response):
    usage = getattr(response, 'usage', None)
    for key in ('input_tokens', 'output_tokens'):
        count = getattr(usage, key, None)
        if type(count) is int and count >= 0:
            span.set_attribute('gen_ai.usage.'+key, count)
    span.set_status(StatusCode.OK if getattr(response, 'status', None) == 'completed' else StatusCode.ERROR)


@asynccontextmanager
async def model_stream(result, span):
    async def events(source):
        async for event in source:
            if event.type in ('response.completed', 'response.incomplete', 'response.failed'):
                record_usage(span, event.response)
            yield event
    try:
        async with result as source:
            yield events(source)
    finally:
        span.end()


def record_message(span, role, text):
    if span and os.getenv('FDE_TRACE_ENTERPRISE_TURNS') == '1':
        from fde.turn_trace import message, safe_text
        direction = 'input' if role == 'user' else 'output'
        span.set_attribute(f'gen_ai.{direction}.messages', message(role, safe_text(text)))


async def measured_research(run, payload, tracer, updates=None):
    timeline = []
    saved = {}

    async def progress(event):
        if event.get('type') == 'checkpoint':
            evidence = event.get('evidence')
            if isinstance(evidence, dict):
                saved.clear()
                saved.update({ref: item for ref, item in evidence.items()
                              if isinstance(ref, str) and isinstance(item, dict) and vendors.is_source(ref, item.get('url'))
                              and item.get('title') and item.get('quote')})
            return
        if (event.get('type') != 'progress' or event.get('step') not in RESEARCH_PHASES
                or type(event.get('seconds')) not in (float, int) or not 0 <= event['seconds'] <= JOB_SECONDS
                or len(timeline) >= 512):
            return
        step = dict(step=event['step'], seconds=event['seconds'])
        timeline.append(step)
        if updates is not None:
            counts = {key: value for key, value in event.get('usage', {}).items()
                      if key in ('lead', 'reviewer', 'tools', 'tokens') and type(value) is int and value >= 0}
            updates.put_nowait(dict(step, **counts))

    version = os.getenv('FOUNDRY_AGENT_VERSION', 'local')
    attributes = {'gen_ai.agent.name': NAME, 'gen_ai.agent.version': version, 'gen_ai.agent.id': f'{NAME}:{version}',
                  'azure.ai.agentserver.agent_name': NAME, 'azure.ai.agentserver.agent_version': version,
                  'gen_ai.operation.name': 'invoke_agent', 'http.request.method': 'POST'}
    with (tracer.start_as_current_span('invoke_agent '+NAME, kind=SpanKind.SERVER, attributes=attributes,
          record_exception=False, set_status_on_exception=False) if tracer else nullcontext()) as span:
        stage = 'research'
        try:
            if payload.get('question'):
                record_message(span, 'user', payload['question'])
            output = await run(payload, None, progress, design=True)
            recoverable = (output.get('type') == 'error' and output.get('code') in {
                'unverified_link', 'no_final_answer', 'output_limit', 'unexpected_tool', 'incomplete', 'model_read_timeout'
            }) or (output.get('type') == 'result' and not output.get('out_of_scope') and
                   (output.get('unmatched') or not output.get('citations') and output.get('depth') != 'quick'))
            if saved and recoverable and output.get('depth') != 'design':
                stage = 'rewrite'
                if span:
                    span.set_attribute('fde.research_retry', True)
                first = output
                output = await run(payload, dict(saved), progress, design=False)
                output['usage'] = {key: first.get('usage', {}).get(key, 0) + output.get('usage', {}).get(key, 0)
                                   for key in ('lead', 'reviewer', 'tools', 'tokens')}
                output['seconds'] = first.get('seconds', 0) + output.get('seconds', 0)
            if span and output.get('type') == 'error':
                code = output.get('code')
                span.set_attribute('fde.failure_code', code if code in {
                    'unverified_link', 'no_final_answer', 'output_limit', 'unexpected_tool', 'incomplete',
                    'model_read_timeout', 'model_timeout', 'model_rate_limit', 'turn_timeout', 'output_rejected',
                    'model_connection', 'model_access', 'run_failed'} else 'other')
            stage = 'validation'
            result = public_result(output)
            if not result.get('out_of_scope'):
                stage = 'formatting'
                result['run'] = run_details(output, timeline)
                record_message(span, 'assistant', result['report'])
            else:
                from fde.runtime import SCOPE_MESSAGE
                record_message(span, 'assistant', SCOPE_MESSAGE)
        except BaseException as error:
            if span:
                interrupted = isinstance(error, asyncio.CancelledError)
                span.set_status(StatusCode.ERROR)
                span.set_attribute('fde.outcome', 'interrupted' if interrupted else 'failed')
                span.set_attribute('http.response.status_code', 499 if interrupted else 500)
                span.set_attribute('fde.failure_stage', stage)
                if timeline:
                    span.set_attribute('fde.last_step', timeline[-1]['step'])
                if interrupted:
                    record_message(span, 'assistant', 'Research interrupted. No final answer was returned.')
                elif isinstance(error, Exception):
                    from fde.turn_trace import FAILURE_MESSAGES
                    record_message(span, 'assistant', FAILURE_MESSAGES['public_research_failed'])
            raise
        if span:
            span.set_attribute('fde.outcome', 'out_of_scope' if result.get('out_of_scope') else 'succeeded')
            span.set_attribute('http.response.status_code', 200)
            span.set_attribute('fde.citations', len(result.get('passages', [])))
            for field in ('lead', 'tools', 'tokens'):
                count = output.get('usage', {}).get(field)
                if type(count) is int and count >= 0:
                    span.set_attribute('fde.'+field, count)
            span.set_status(StatusCode.OK)
        return result


async def stream(run, payload, tracer):
    updates = asyncio.Queue()
    task = asyncio.create_task(measured_research(run, payload, tracer, updates))
    task.add_done_callback(lambda finished: updates.put_nowait(None))
    try:
        yield ': ready\n\n'
        async with asyncio.timeout(JOB_SECONDS):
            while True:
                try:
                    update = await asyncio.wait_for(updates.get(), timeout=15)
                except TimeoutError:
                    yield ': running\n\n'
                    continue
                if update is None:
                    break
                yield 'event: progress\ndata: ' + json.dumps(update, separators=(',', ':')) + '\n\n'
            result = await task
        yield 'data: ' + json.dumps(result, separators=(',', ':')) + '\n\n'
    except Exception:
        yield 'data: {"error":"public_research_failed"}\n\n'
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def create_agent(run=None):
    server = InvocationAgentServerHost(configure_observability=None, access_log=None)
    tracer = None
    if run is None:
        solo.check_access()
        account = os.environ['FDE_ACCOUNT']
        if (os.getenv('FOUNDRY_AGENT_NAME') != NAME or not os.getenv('FOUNDRY_AGENT_ID')
                or os.getenv('OTEL_SDK_DISABLED') != 'false' or os.getenv('FDE_TRACE_PUBLIC_TURNS') != '0'
                or os.getenv('FDE_TRACE_METADATA') != '1' or os.getenv('OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT') != 'false'
                or os.getenv('FDE_PILOT_ATTACHMENTS') != '0' or os.getenv('FDE_ENABLE_KNOWLEDGE') != '0'
                or not re.fullmatch(r'ai-fdek-[a-z0-9]{13}', account)):
            raise RuntimeError('Invalid enterprise research configuration.')
        identity = ManagedIdentityCredential()
        client = AsyncOpenAI(base_url=f'https://{account}.openai.azure.com/openai/v1/', max_retries=0, timeout=45,
                             api_key=get_bearer_token_provider(identity, FOUNDRY_SCOPE))
        deployment = os.environ['FDE_DEPLOYMENT']
        if deployment not in ANSWER_MODELS:
            raise RuntimeError('Unexpected research deployment.')

        async def create(**options):
            span = tracer.start_span('chat '+deployment, kind=SpanKind.CLIENT, attributes={
                'gen_ai.operation.name': 'chat', 'gen_ai.provider.name': 'azure.ai.openai',
                'gen_ai.request.model': deployment, 'gen_ai.agent.name': NAME})
            try:
                result = await client.responses.create(**options)
                if options.get('stream'):
                    return model_stream(result, span)
                record_usage(span, result)
            except BaseException:
                span.set_status(StatusCode.ERROR)
                span.end()
                raise
            span.end()
            return result

        run = Research(SimpleNamespace(name=deployment, client=SimpleNamespace(responses=SimpleNamespace(create=create))), kind=EnterpriseQuestion)
        upstream = server.router.lifespan_context

        @asynccontextmanager
        async def lifespan(app):
            nonlocal tracer
            with MonitorIdentity() as monitor:
                async with identity, client, upstream(app) as state:
                    provider = monitor_provider(monitor)
                    tracer = provider.get_tracer('fde.enterprise.research')
                    try:
                        yield state
                    finally:
                        await asyncio.to_thread(provider.shutdown)

        server.router.lifespan_context = lifespan

    @server.invoke_handler
    async def invoke(request: Request):
        headers = {'Cache-Control': 'no-store, no-transform', 'X-Accel-Buffering': 'no'}
        try:
            payload = public_request(await body(request))
        except (ValueError, HTTPException, SourceError):
            return JSONResponse({'detail': 'Expected a public Azure question.'}, 422, headers=headers)
        return StreamingResponse(stream(run, payload, tracer), media_type='text/event-stream', headers=headers)

    return server


async def rehearsal(payload, checkpoint, publish, *, design):
    return dict(type='result', text='Offline fixture only [MS1:P1]', citations={'MS1:P1':dict(
        title='Synthetic offline fixture', url='https://learn.microsoft.com/en-us/azure/backup/backup-overview',
        quote='Offline fixture only')})


if __name__ == '__main__':
    offline = (os.getenv('FDE_ENTERPRISE_INSPECTOR') == '1' and os.getenv('FDE_RUN_LIVE') == '0'
               and not os.getenv('FOUNDRY_AGENT_ID') and not os.getenv('WEBSITE_HOSTNAME'))
    create_agent(rehearsal if offline else None).run()