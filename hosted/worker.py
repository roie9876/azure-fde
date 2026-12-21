"""Stateless Foundry Invocations worker. The gateway owns the queue and retry policy."""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

from azure.ai.agentserver.invocations import InvocationAgentServerHost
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
from fde.runtime import SourceError
from pilot.app import body
from pilot.runner import JOB_SECONDS, Research, prepare
from research import fde_public, solo


NAME = 'fde-background-pilot'


def trace_provider(identity, vault):
    with SecretClient(vault_url=f'https://{vault}.vault.azure.net', credential=identity) as client:
        destination = client.get_secret('agent-monitor').value
    provider = TracerProvider(resource=Resource({'service.name': NAME}))
    exporter = AzureMonitorTraceExporter(connection_string=destination, credential=identity, disable_offline_storage=True)
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=1000))
    return provider


async def stream(run, payload, checkpoint, tracer):
    queue = asyncio.Queue(maxsize=16)
    version = os.getenv('FOUNDRY_AGENT_VERSION', 'local')
    attributes = {'gen_ai.agent.name': NAME, 'gen_ai.agent.version': version,
                  'gen_ai.agent.id': os.getenv('FOUNDRY_AGENT_INSTANCE_CLIENT_ID') or f'{NAME}:{version}',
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
            if not isinstance(data, dict) or set(data) != {'job', 'ticket'}:
                raise ValueError('Expected a gateway job.')
            payload, checkpoint = await asyncio.to_thread(load, data['job'], data['ticket'])
            prepare(payload)
            tracer = await get_tracer()
        except (ValueError, SourceError, HTTPException):
            return JSONResponse({'detail': 'Invalid public request.'}, status_code=422)
        except Exception:
            return JSONResponse({'detail': 'Hosted dependencies unavailable.'}, status_code=503)
        return StreamingResponse(stream(run, payload, checkpoint, tracer), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store'})

    return server


def create_worker():
    from pilot.storage import BlobJobs

    account = os.environ['FDE_PILOT_ACCOUNT']
    deployment = os.environ['FDE_PILOT_DEPLOYMENT']
    vault = os.environ['FDE_VAULT']
    if (not fde_public.hosted_worker() or os.getenv('OTEL_SDK_DISABLED') != 'false'
            or os.getenv('FDE_TRACE_METADATA') != '1' or os.getenv('OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT') != 'false'
            or not re.fullmatch(r'[A-Za-z0-9-]{2,64}', account) or not re.fullmatch(r'[A-Za-z0-9-]{3,24}', vault)
            or not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', deployment)):
        raise RuntimeError('Expected a managed, metadata-only Foundry research worker.')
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
        attributes = {'gen_ai.request.model': deployment, 'gen_ai.operation.name': 'responses',
                      'gen_ai.provider.name': 'azure.ai.openai', 'gen_ai.agent.name': NAME}
        with tracer.start_as_current_span('responses ' + deployment, kind=SpanKind.CLIENT, attributes=attributes,
                                          record_exception=False, set_status_on_exception=False) as span:
            try:
                result = await client.responses.create(**options)
            except Exception as error:
                span.set_status(StatusCode.ERROR)
                if type(getattr(error, 'status_code', None)) is int:
                    span.set_attribute('http.response.status_code', error.status_code)
                raise
            span.set_status(StatusCode.OK)
            return result

    model = SimpleNamespace(name=deployment, client=SimpleNamespace(responses=SimpleNamespace(create=create)))
    server = build_server(Research(model), jobs.load, get_tracer)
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