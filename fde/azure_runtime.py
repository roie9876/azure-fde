"""Separate App Service entry points for the enterprise gateway and queue consumer."""

import asyncio
import json
import logging
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import Context
from functools import partial
from ipaddress import ip_address
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import gmtime
from uuid import UUID

import httpx
from azure.identity import ManagedIdentityCredential as StorageIdentity
from azure.identity.aio import ManagedIdentityCredential, get_bearer_token_provider
from fastapi import FastAPI
from openai import AsyncOpenAI

from . import indexing, setup_page
from .azure_catalog import AzureCatalog
from .azure_library import AzureLibrary, IngestionWorker, events
from .azure_storage import AzureStorage, Copies
from .external import ConnectorTrust, ExternalSources, approved_locations, github_assertion
from .foundry_index import FoundryIndex
from .graphs import CONTAINER, ROUTING, GraphWriter, ManagedGraphs, RetrievalChoice
from .history import History, TableRows
from .identity import EnterpriseEntra
from .ingestion import ANALYZER_VERSION, LibraryAnalyzer
from .onboarding import GROUPS
from .runtime import ANSWER_MODELS, FOUNDRY_SCOPE, SMALL_MODEL, ResearchFailure


def app_service_peer():
    from ipaddress import IPv4Address
    from pathlib import Path

    try:
        routes = Path('/proc/net/route').read_text(encoding='ascii').splitlines()[1:]
        gateways = []
        for line in routes:
            _, destination, gateway, flags, _, _, _, mask, *_ = line.split()
            if destination == mask == '00000000' and int(flags, 16) & 1:
                if not int(flags, 16) & 2:
                    return None
                gateways.append(IPv4Address(bytes.fromhex(gateway)[::-1]))
        if len(gateways) == 1 and gateways[0].is_link_local:
            return str(gateways[0])
    except (OSError, ValueError):
        return None
    return None


def gateway_proxies(value):
    try:
        peers = [ip_address(peer.strip()) for peer in value.split(',')]
    except ValueError:
        raise ValueError('Configure FORWARDED_ALLOW_IPS with reviewed proxy IP addresses only.') from None
    if (not 1 <= len(peers) <= 32 or len(set(peers)) != len(peers)
            or any(peer.is_unspecified or peer.is_multicast or getattr(peer, 'scope_id', None) for peer in peers)):
        raise ValueError('Expected a bounded list of distinct proxy IP addresses.')
    return ','.join(map(str, peers))


def settings(role):
    auth = EnterpriseEntra.from_env()
    if (role not in ('gateway', 'worker') or os.getenv('FDE_ENTERPRISE_ROLE') != role
            or os.getenv('FDE_RUN_LIVE') != '1' or os.getenv('FDE_MANAGED_IDENTITY') != '1'
            or os.getenv('OTEL_SDK_DISABLED') != 'true' or os.getenv('FDE_PILOT_LIVE', '0') != '0'
            or any(os.getenv(name) for name in ('FOUNDRY_AGENT_ID', 'FDE_PILOT_GATEWAY', 'FDE_HOSTED_ENDPOINT',
                                                 'FDE_PUBLIC_ENDPOINT', 'FDE_LIBRARY_CLAMSCAN', 'FDE_SUBSCRIPTION'))):
        raise ValueError('Expected an isolated enterprise App Service role with tracing off.')
    suffix = os.environ['FDE_INSTALLATION_SUFFIX']
    if not re.fullmatch('[a-z0-9]{13}', suffix):
        raise ValueError('Invalid K02 installation suffix.')
    expected = {'WEBSITE_SITE_NAME': ('fde-workspace-' if role == 'gateway' else 'fde-ingest-') + suffix,
                'FDE_LIBRARY_ACCOUNT': 'stfdelib'+suffix, 'FDE_ACCOUNT': 'ai-fdek-'+suffix,
                'FDE_IQ_SERVICE': 'srch-fde-'+suffix, 'FDE_SOURCE_CATALOG': 'FdeSources',
                'FDE_INGESTION_QUEUE': 'ingestion', 'FDE_ORIGINALS_CONTAINER': 'originals',
                'FDE_ANALYSIS_CONTAINER': 'analysis', 'FDE_DEPLOYMENT': 'gpt-5.4-mini',
                'FDE_ANALYSIS_DEPLOYMENT': 'gpt-5.4-mini', 'FDE_EMBEDDING_DEPLOYMENT': 'text-embedding-3-large'}
    if any(os.getenv(key) != value for key, value in expected.items()):
        raise ValueError('The App Service or storage and AI resources do not match the K02 installation.')
    if role == 'gateway':
        gateway_proxies(os.getenv('FORWARDED_ALLOW_IPS', '127.0.0.1'))
    if os.getenv('FDE_ENTITY_GRAPHS', '0') not in ('0', '1'):
        raise ValueError('FDE_ENTITY_GRAPHS must be 0 or 1.')
    mode = os.getenv('FDE_FILE_SCAN_MODE', 'defender')
    group = os.getenv('WEBSITE_RESOURCE_GROUP', '')
    if mode == 'defender':
        match = re.fullmatch(r'/subscriptions/([a-f0-9-]{36})/resourceGroups/([\w.()-]+)/providers/Microsoft\.EventGrid/topics/fde-scans-'+suffix,
                             os.getenv('FDE_SCAN_TOPIC', ''), re.I)
        if not match or not UUID(match[1]).int or match[2].lower() != group.lower():
            raise ValueError('Configure a dedicated Defender scan topic before activation.')
    elif mode != 'pilot' or not re.fullmatch(r'[\w.()-]{1,90}', group):
        raise ValueError('Expected a known file scan mode and App Service resource group.')
    elif os.getenv('FDE_LIBRARY_RESOURCE_ID') or os.getenv('FDE_GRAPH_RELEASES') or os.getenv('FDE_ENTITY_GRAPHS') == '1':
        storage = f'/resourceGroups/{group}/providers/Microsoft.Storage/storageAccounts/stfdelib{suffix}'
        match = re.fullmatch(r'/subscriptions/([a-f0-9-]{36})'+re.escape(storage), os.getenv('FDE_LIBRARY_RESOURCE_ID', ''), re.I)
        if not match or not UUID(match[1]).int:
            raise ValueError('The graph storage resource must match the enterprise library.')
    if role == 'worker' and any(os.getenv(name) for name in ('FDE_CONFIG_CLIENT_ID', 'FDE_GITHUB_APP_ID', 'FDE_GITHUB_APP_PEM',
                                                             'FDE_GRAPH_RELEASES', 'FDE_GRAPH_HANDOFFS')):
        raise ValueError('The worker cannot use gateway credentials.')
    principal = UUID(os.environ['FDE_IDENTITY_CLIENT_ID'])
    if not principal.int or role == 'gateway' and (not UUID(os.environ['FDE_CONFIG_CLIENT_ID']).int
                                                  or UUID(os.environ['FDE_CONFIG_CLIENT_ID']) == principal):
        raise ValueError('Distinct managed identity client IDs required.')
    return auth


def catalog_for(auth, stack, role):
    from azure.storage.blob import ContainerClient

    account = os.environ['FDE_LIBRARY_ACCOUNT']
    assignment = 'FDE_CONFIG_CLIENT_ID' if role == 'gateway' else 'FDE_IDENTITY_CLIENT_ID'
    identity = stack.enter_context(StorageIdentity(client_id=os.environ[assignment]))
    store = AzureStorage(account, f'{auth.tenant}:{auth.audience}', identity)
    stack.callback(store.close)

    def copies(name, credential):
        container = stack.enter_context(ContainerClient(f'https://{account}.blob.core.windows.net', name,
                                                         credential=credential, retry_total=1, connection_timeout=10,
                                                         read_timeout=30, logging_enable=False))
        return Copies(container, store.partition, kind=name)

    groups = {key: value for key in GROUPS if (value := os.getenv('FDE_GROUP_' + key.upper() + '_ID'))}
    pipeline = indexing.identifier('azure-v2', os.environ['FDE_ACCOUNT'], os.environ['FDE_IQ_SERVICE'],
                                   os.environ['FDE_ANALYSIS_DEPLOYMENT'], os.environ['FDE_EMBEDDING_DEPLOYMENT'])
    locations = approved_locations(os.getenv('FDE_EXTERNAL_SCOPES', '[]'))
    trust = ConnectorTrust.model_validate_json(os.getenv('FDE_CONNECTOR_TRUST', '{}'))
    connectors = None
    if locations or trust.sharepoint_host or trust.onedrive_host or trust.github_installation:
        if role == 'gateway' and (trust.github_installation or any(item.provider == 'github' for item in locations.values())):
            if not os.getenv('FDE_GITHUB_APP_ID', '').isdigit() or not os.getenv('FDE_GITHUB_APP_PEM', '').startswith('-----BEGIN '):
                raise ValueError('GitHub requires an approved installation and a resolved signing-key reference.')
        client = stack.enter_context(httpx.Client(timeout=12, follow_redirects=False, trust_env=False)) if role == 'gateway' else None
        connectors = ExternalSources(auth, locations, identity=identity if role == 'gateway' else None, client=client, trust=trust,
                                     github_assertion=github_assertion if role == 'gateway' else None)
    catalog = AzureCatalog(store, copies('originals', identity), auth, groups=groups, pipeline=pipeline, connectors=connectors,
                           scan_topic=os.getenv('FDE_SCAN_TOPIC', ''), scan_mode=os.getenv('FDE_FILE_SCAN_MODE', 'defender'))
    reader = stack.enter_context(StorageIdentity(client_id=os.environ['FDE_IDENTITY_CLIENT_ID'])) if role == 'gateway' else identity
    return catalog, copies('analysis', reader)


async def read_learn(topic):
    from . import dialogue, learn

    async with httpx.AsyncClient(timeout=12, follow_redirects=False, trust_env=False) as client:
        async with learn.document_session(client) as session:
            return await dialogue.LearnReader(session, client)(topic)


async def hosted_research(client, credential, account, public_question, *, progress=None, traceparent=None, earlier=(), skills=None, vendors=None):
    from httpx_sse import aconnect_sse

    endpoint = (f'https://{account}.services.ai.azure.com/api/projects/fde-enterprise'
                '/agents/fde-enterprise-research/endpoint/protocols/invocations')
    token = await credential.get_token(FOUNDRY_SCOPE)
    headers = {'Authorization': 'Bearer '+token.token}
    if traceparent:
        headers['traceparent'] = traceparent
    async with aconnect_sse(client, 'POST', endpoint, params={'api-version':'v1'},
                            headers=headers,
                            json={'public_question':public_question, **({'earlier':list(earlier)} if earlier else {}),
                                  **({'skills':skills} if skills else {}),
                                  **({'vendors':vendors} if vendors else {})},
                            follow_redirects=False) as stream:
        stream.response.raise_for_status()
        async for event in stream.aiter_sse():
            if len(event.data) > 512000:
                raise ValueError('Research result too large.')
            result = event.json()
            if event.event == 'progress':
                if progress is not None:
                    progress(result)
                continue
            if result == {'out_of_scope': True} and result['out_of_scope'] is True:
                return result
            if (isinstance(result, dict) and result.get('error') == 'public_research_failed'
                    and result.keys() == {'error', 'code', 'tools', 'queries', 'guides'}):
                raise ResearchFailure(result['code'], tools=result['tools'], queries=result['queries'], guides=result['guides'])
            if (not isinstance(result, dict) or not {'report', 'passages'} <= result.keys()
                    or result.keys() - {'report', 'passages', 'depth', 'views', 'topology_error', 'run'}):
                raise ValueError('No public research result.')
            return result
    raise ValueError('Public research was interrupted.')


def publication_logging(stack, role, directory=Path('/home/LogFiles/Application')):
    formatter = logging.Formatter(f'%(asctime)sZ FDE role={role} %(message)s', datefmt='%Y-%m-%dT%H:%M:%S')
    formatter.converter = gmtime

    def attach(handler):
        handler.setFormatter(formatter)
        events.addHandler(handler)
        stack.callback(handler.close)
        stack.callback(events.removeHandler, handler)

    stack.callback(events.setLevel, events.level)
    stack.callback(setattr, events, 'propagate', events.propagate)
    events.setLevel(logging.INFO)
    events.propagate = False
    attach(logging.StreamHandler())
    if os.getenv('WEBSITE_INSTANCE_ID'):
        try:
            directory.mkdir(parents=True, exist_ok=True)
            attach(RotatingFileHandler(directory/'fde.log', maxBytes=1024*1024, backupCount=1, encoding='utf-8'))
        except OSError:
            events.warning('log_file unavailable')
    events.info('startup')


async def run_background(action, interval, operation):
    while True:
        try:
            worked = await action()
        except Exception:
            events.warning('background operation=%s retry=scheduled', operation)
            worked = False
        await asyncio.sleep(0.1 if worked else interval)


@asynccontextmanager
async def background(stack, role, *operations):
    async with stack:
        publication_logging(stack, role)
        tasks = [asyncio.create_task(run_background(action, delay, name)) for name, action, delay in operations]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def setup_pending():
    return os.getenv('FDE_SETUP_PENDING') == '1'


def create_gateway():
    if setup_pending():
        return setup_page.create_app()
    from . import dialogue, enterprise
    from .graph_checks import approved_graphs, approved_handoffs
    from .graph_reader import GraphReader
    from .model import AzureModel
    from .skill_store import TABLE as SKILLS_TABLE, SkillStore

    auth = settings('gateway')
    interactive = os.getenv('FDE_INTERACTIVE_DEPLOYMENT', SMALL_MODEL)
    if interactive not in ANSWER_MODELS:
        raise ValueError('Unknown Enterprise interactive deployment.')
    releases = approved_graphs(os.getenv('FDE_GRAPH_RELEASES', '[]'))
    handoffs = approved_handoffs(os.getenv('FDE_GRAPH_HANDOFFS', '[]'))
    stack = AsyncExitStack()
    catalog, analysis = catalog_for(auth, stack, 'gateway')
    config = ManagedIdentityCredential(client_id=os.environ['FDE_CONFIG_CLIENT_ID'])
    stack.push_async_callback(config.close)
    model = AzureModel(deployment=interactive)
    stack.push_async_callback(model.close)
    index = FoundryIndex(os.environ['FDE_IQ_SERVICE'], os.environ['FDE_ACCOUNT'], configuration=config,
                         writer=None, reader=model.credential, embeddings=None)
    stack.push_async_callback(index.close)
    graphs = None
    if catalog.scan_required:
        group = re.split('/providers/', os.environ['FDE_SCAN_TOPIC'], maxsplit=1, flags=re.I)[0]
        storage = group + '/providers/Microsoft.Storage/storageAccounts/' + catalog.store.account
    else:
        storage = os.getenv('FDE_LIBRARY_RESOURCE_ID', '')
    if releases:
        graphs = GraphReader(index, storage, releases)

    async def route(question, methods):
        context = json.dumps(dict(methods=methods, question=question))
        choice, _ = await asyncio.create_task(model.review(index.planner, ROUTING, context, RetrievalChoice), context=Context())
        return (choice.method if choice.method in methods else 'agentic'), choice.names

    library = AzureLibrary(catalog, analysis, index, graphs=graphs, handoffs=handoffs, router=route,
                           managed=ManagedGraphs(index, storage, enabled=os.getenv('FDE_ENTITY_GRAPHS') == '1'))
    research = None
    if os.getenv('FDE_ENTERPRISE_RESEARCH') == '1':
        client = httpx.AsyncClient(timeout=httpx.Timeout(220, connect=10), trust_env=False)
        stack.push_async_callback(client.aclose)
        research = partial(hosted_research, client, model.credential, os.environ['FDE_ACCOUNT'])
    recorder = None
    record_text = os.getenv('FDE_TRACE_ENTERPRISE_TURNS') == '1'
    if record_text or os.getenv('APPLICATIONINSIGHTS_CONNECTION_STRING'):
        from .turn_trace import turn_recorder
        recorder = turn_recorder(stack, text=record_text)
    history = None
    if days := os.getenv('FDE_CHAT_DAYS'):
        history = History(TableRows(catalog.store), catalog.installation, days=int(days))
    skills = SkillStore(TableRows(catalog.store, SKILLS_TABLE), catalog.installation)
    chat = dialogue.Dialogue(library, learn=read_learn, model=model, collections=catalog, research=research,
                             image_reader=library.question_images, recorder=recorder, record_text=record_text, history=history, skills=skills)
    stack.push_async_callback(chat.close)
    operations = [('maintenance', library.maintain, 5)]
    if history:
        operations.append(('chat_cleanup', lambda: asyncio.to_thread(history.sweep), 600))

    @asynccontextmanager
    async def lifespan(app):
        async with background(stack, 'gateway', *operations):
            yield

    app = enterprise.workspace_routes(auth, library, chat, lifespan, azure=True, proxy_peer=app_service_peer())
    if os.getenv('APPLICATIONINSIGHTS_CONNECTION_STRING'):
        from . import telemetry
        telemetry.start(stack, 'gateway', events, app)
    return app


def create_worker():
    if setup_pending():
        return setup_page.create_app()
    auth = settings('worker')
    from azure.ai.contentunderstanding.aio import ContentUnderstandingClient

    stack = AsyncExitStack()
    catalog, analysis = catalog_for(auth, stack, 'worker')
    identity = ManagedIdentityCredential(client_id=os.environ['FDE_IDENTITY_CLIENT_ID'])
    stack.push_async_callback(identity.close)
    account = os.environ['FDE_ACCOUNT']
    analyzer = ContentUnderstandingClient(endpoint=f'https://{account}.services.ai.azure.com', credential=identity,
                                          api_version=ANALYZER_VERSION, logging_enable=False)
    stack.push_async_callback(analyzer.close)
    client = AsyncOpenAI(base_url=f'https://{account}.openai.azure.com/openai/v1/',
                         api_key=get_bearer_token_provider(identity, FOUNDRY_SCOPE), timeout=45, max_retries=0)
    stack.push_async_callback(client.close)
    index = FoundryIndex(os.environ['FDE_IQ_SERVICE'], account, configuration=None, reader=None,
                         writer=identity, embeddings=client.embeddings)
    stack.push_async_callback(index.close)
    entity = os.getenv('FDE_ENTITY_GRAPHS') == '1'
    container = None
    if entity:
        from azure.storage.blob import ContainerClient
        credential = stack.enter_context(StorageIdentity(client_id=os.environ['FDE_IDENTITY_CLIENT_ID']))
        container = stack.enter_context(ContainerClient(f"https://{os.environ['FDE_LIBRARY_ACCOUNT']}.blob.core.windows.net",
            CONTAINER, credential=credential, retry_total=1, connection_timeout=10, read_timeout=30, logging_enable=False))
    worker = IngestionWorker(catalog, analysis, index, lambda scan: LibraryAnalyzer(analyzer, scan=scan), catalog.scan_topic,
                             graphs=GraphWriter(index, container), entity=entity)

    @asynccontextmanager
    async def lifespan(app):
        operations = [('ingestion', lambda: worker.consume('ingestion'), 5),
                      ('cleanup', lambda: asyncio.to_thread(worker.purge_analysis), 10), ('heartbeat', worker.heartbeat, 60)]
        if catalog.scan_required:
            operations.insert(0, ('scan', lambda: worker.consume('scan-results'), 3))
        async with background(stack, 'worker', *operations):
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    if os.getenv('APPLICATIONINSIGHTS_CONNECTION_STRING'):
        from . import telemetry
        telemetry.start(stack, 'worker', events)

    @app.get('/healthz')
    def health():
        return {'ready': True}

    return app