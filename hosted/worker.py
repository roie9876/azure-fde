"""Stateless Foundry Invocations worker. The gateway owns the queue and retry policy."""

import asyncio
import functools
import json
import os
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

from azure.ai.agentserver.invocations import InvocationAgentServerHost
from azure.ai.contentunderstanding.aio import ContentUnderstandingClient
from azure.identity import ManagedIdentityCredential
from azure.identity.aio import ManagedIdentityCredential as AsyncIdentity, get_bearer_token_provider
from azure.keyvault.secrets import SecretClient
from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from openai import AsyncOpenAI
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, StatusCode

from fde.model import FOUNDRY_SCOPE
from fde.runtime import SourceError, public_question
from pilot import documents
from pilot.app import body
from pilot.runner import JOB_SECONDS, TRACE_NOTICE, Research, prepare
from research import app_service, fde_public, solo


NAME = 'fde-background-pilot'


def trace_provider(identity, vault):
    with SecretClient(vault_url=f'https://{vault}.vault.azure.net', credential=identity) as client:
        destination = client.get_secret('agent-monitor').value
    provider = TracerProvider(resource=Resource({'service.name': NAME}))
    exporter = AzureMonitorTraceExporter(connection_string=destination, credential=identity, disable_offline_storage=True)
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=1000))
    return provider


def record_model_usage(span, response):
    usage = getattr(response, 'usage', None)
    for field in ('input_tokens', 'output_tokens'):
        count = getattr(usage, field, None)
        if type(count) is int and count >= 0:
            span.set_attribute('gen_ai.usage.' + field, count)
    model = getattr(response, 'model', None)
    if isinstance(model, str) and model:
        span.set_attribute('gen_ai.response.model', model)
    span.set_status(StatusCode.OK if getattr(response, 'status', None) == 'completed' else StatusCode.ERROR)


@asynccontextmanager
async def traced_stream(result, span):
    async def events(source):
        async for event in source:
            if event.type in ('response.completed', 'response.incomplete', 'response.failed'):
                record_model_usage(span, event.response)
            yield event

    try:
        async with result as source:
            yield events(source)
    finally:
        span.end()


def trace_message(role, text):
    part = {'type': 'text', 'content': text}
    message = {'role': role, 'parts': [part]}
    if role == 'assistant':
        message['finish_reason'] = 'stop'
    encoded = json.dumps([message], ensure_ascii=False)
    while len(encoded.encode()) > 8100:
        part['content'] = part['content'][:int(len(part['content']) * 0.85)] + ' [truncated]'
        encoded = json.dumps([message], ensure_ascii=False)
    return encoded


def record_turn(span, payload, terminal):
    if (not app_service.trace_public_turns() or payload.get('trace_notice') != TRACE_NOTICE
            or terminal.get('out_of_scope') or not terminal.get('text')):
        return
    try:
        public_question(terminal['text'])
    except SourceError:
        return
    span.set_attribute('gen_ai.input.messages', trace_message('user', payload['question']))
    span.set_attribute('gen_ai.output.messages', trace_message('assistant', terminal['text']))


async def stream(run, payload, checkpoint, tracer):
    queue = asyncio.Queue(maxsize=16)
    version = os.getenv('FOUNDRY_AGENT_VERSION', 'local')
    attributes = {'gen_ai.agent.name': NAME, 'gen_ai.agent.version': version,
                  'gen_ai.agent.id': f'{NAME}:{version}',
                  'gen_ai.operation.name': 'invoke_agent', 'azure.ai.agentserver.agent_name': NAME,
                  'azure.ai.agentserver.agent_version': version, 'http.request.method': 'POST'}

    async def execute():
        with tracer.start_as_current_span('invoke_agent ' + NAME, kind=SpanKind.SERVER, attributes=attributes,
                                          record_exception=False, set_status_on_exception=False) as span:
            try:
                async with asyncio.timeout(JOB_SECONDS):
                    terminal = await run(payload, checkpoint, queue.put)
            except asyncio.CancelledError:
                span.set_attribute('fde.outcome', 'cancelled')
                raise
            except TimeoutError:
                terminal = dict(type='error', code='turn_timeout', message='Research deadline reached.')
            except Exception:
                terminal = dict(type='error', code='run_failed', message='Research could not finish.')
            success = terminal['type'] == 'result'
            if success:
                record_turn(span, payload, terminal)
            span.set_status(StatusCode.OK if success else StatusCode.ERROR)
            span.set_attribute('fde.outcome', 'succeeded' if success else 'failed')
            span.set_attribute('http.response.status_code', 200 if success else 500)
            for field in ('lead', 'tools', 'tokens'):
                count = terminal.get('usage', {}).get(field)
                if type(count) is int:
                    span.set_attribute('fde.' + field, count)
            terminal['trace_id'] = format(span.get_span_context().trace_id, '032x')
        await queue.put(terminal)

    task = asyncio.create_task(execute())
    try:
        yield ': ready\n\n'
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=15)
            except TimeoutError:
                yield ': running\n\n'
                continue
            yield 'data: ' + json.dumps(event, separators=(',', ':')) + '\n\n'
            if event['type'] in ('result', 'error'):
                break
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def build_server(run, load, get_tracer):
    server = InvocationAgentServerHost(configure_observability=None, access_log=None)

    @server.invoke_handler
    async def invoke(request: Request):
        try:
            data = await body(request)
            if (not isinstance(data, dict) or set(data) - {'design'} != {'job', 'ticket'}
                    or data.get('design') not in (None, False)):
                raise ValueError('Expected a gateway job.')
            payload, checkpoint = await asyncio.to_thread(load, data['job'], data['ticket'])
            if (app_service.trace_public_turns() and isinstance(payload, dict)
                    and payload.get('trace_notice') != TRACE_NOTICE and payload.get('public_attachment')):
                return JSONResponse({'detail': 'Reload the public data notice before uploading.'}, status_code=409)
            prepare(payload)
            tracer = await get_tracer()
        except (ValueError, SourceError, HTTPException):
            return JSONResponse({'detail': 'Invalid public request.'}, status_code=422)
        except Exception:
            return JSONResponse({'detail': 'Hosted dependencies unavailable.'}, status_code=503)
        turn = functools.partial(run, design=False) if data.get('design') is False else run
        return StreamingResponse(stream(turn, payload, checkpoint, tracer), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store'})

    return server


def create_worker():
    app_service.require_public_profile()
    from pilot.storage import BlobJobs

    account = os.environ['FDE_PILOT_ACCOUNT']
    deployment = os.environ['FDE_PILOT_DEPLOYMENT']
    vault = os.environ['FDE_VAULT']
    if os.getenv('FDE_PDF_ANALYZER', documents.ANALYZER) != documents.ANALYZER:
        raise RuntimeError('Only the built-in Content Understanding layout analyzer is supported.')
    if (not fde_public.hosted_worker() or os.getenv('OTEL_SDK_DISABLED') != 'false'
            or os.getenv('FDE_TRACE_METADATA') != '1' or os.getenv('OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT') != 'false'
            or not re.fullmatch(r'[A-Za-z0-9-]{2,64}', account) or not re.fullmatch(r'[A-Za-z0-9-]{3,24}', vault)
            or not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', deployment)):
        raise RuntimeError('Expected a managed Foundry worker with automatic content capture off.')
    solo.check_access()
    identity = ManagedIdentityCredential()
    inference = AsyncIdentity()
    client = AsyncOpenAI(base_url=f'https://{account}.openai.azure.com/openai/v1/', max_retries=0, timeout=45,
                         api_key=get_bearer_token_provider(inference, FOUNDRY_SCOPE))
    jobs = BlobJobs(os.environ['FDE_JOB_ACCOUNT'], identity)
    provider = None
    lock = asyncio.Lock()

    async def get_tracer():
        nonlocal provider
        async with lock:
            if provider is None:
                provider = await asyncio.to_thread(trace_provider, identity, vault)
        return provider.get_tracer('azure-fde.hosted')

    async def create(**options):
        tracer = await get_tracer()
        attributes = {'gen_ai.request.model': deployment, 'gen_ai.operation.name': 'chat',
                      'gen_ai.provider.name': 'azure.ai.openai', 'gen_ai.agent.name': NAME}
        span = tracer.start_span('chat ' + deployment, kind=SpanKind.CLIENT, attributes=attributes)
        span.set_status(StatusCode.ERROR)
        try:
            result = await client.responses.create(**options)
        except BaseException as error:
            if type(getattr(error, 'status_code', None)) is int:
                span.set_attribute('http.response.status_code', error.status_code)
            span.end()
            raise
        if options.get('stream'):
            return traced_stream(result, span)
        record_model_usage(span, result)
        span.end()
        return result

    async def layout(attachments, question):
        tracer = await get_tracer()
        attributes = {'gen_ai.operation.name': 'execute_tool', 'gen_ai.tool.name': documents.ANALYZER,
                      'gen_ai.tool.type': 'function', 'gen_ai.agent.name': NAME}
        with tracer.start_as_current_span('execute_tool ' + documents.ANALYZER, kind=SpanKind.CLIENT,
                                          attributes=attributes, record_exception=False, set_status_on_exception=False) as span:
            span.set_status(StatusCode.ERROR)
            async with ContentUnderstandingClient(f'https://{account}.services.ai.azure.com', inference,
                    api_version=documents.API_VERSION, retry_total=0, connection_timeout=10, read_timeout=90) as analyzer:
                parts, summaries = await documents.extract(analyzer, attachments, question)
            for field in ('pages', 'tables', 'rows', 'included_rows'):
                span.set_attribute('fde.pdf.' + field, sum(item[field] for item in summaries))
            span.set_attribute('fde.pdf.partial', any(item['partial'] for item in summaries))
            span.set_status(StatusCode.OK)
            return parts, summaries

    model = SimpleNamespace(name=deployment, client=SimpleNamespace(responses=SimpleNamespace(create=create)))
    server = build_server(Research(model, layout=layout), jobs.load, get_tracer)
    original = server.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with original(app) as state:
                yield state
        finally:
            if provider:
                await asyncio.to_thread(provider.shutdown)
            await client.close()
            await inference.close()
            jobs.close()
            identity.close()

    server.router.lifespan_context = lifespan
    return server


if __name__ == '__main__':
    create_worker().run()