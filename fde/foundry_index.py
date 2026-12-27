"""Foundry IQ data-plane adapter for FDE-managed indexes. No automatic Azure activation."""

import asyncio
import json
import logging
import math
import os
import re
from email.utils import parsedate_to_datetime
from time import time
from uuid import uuid4

import httpx
from azure.core.exceptions import ClientAuthenticationError
from openai import APIError, APIStatusError, RateLimitError

from .identity import EnterpriseEntra
from .graph_checks import PREVIEW_VERSION
from .ingestion import IngestionError


SEARCH_VERSION = '2026-10-01'
SEARCH_SCOPE = 'https://search.azure.com/.default'
RETRIEVE_SECONDS = 60
CAPACITY_FIELDS = ('indexesCount', 'knowledgeSourcesCount', 'knowledgeBasesCount', 'storageSize', 'vectorIndexSize')
TRANSIENT_UPLOAD = {408, 429, 500, 502, 503, 504}
EMBEDDING_BATCH_BYTES = 8192
events = logging.getLogger('fde.publication')


def service_capacity(stats):
    if (not isinstance(stats, dict) or 'error' in stats or '@odata.nextLink' in stats
            or not isinstance(stats.get('counters'), dict)):
        raise IngestionError('incomplete_search')
    counters = {}
    missing, exhausted = [], []
    for name in (*CAPACITY_FIELDS, 'documentCount'):
        field = stats['counters'].get(name, {})
        if not isinstance(field, dict):
            raise IngestionError('incomplete_search')
        usage, quota = field.get('usage'), field.get('quota')
        if any(value is not None and (type(value) is not int or value < 0) for value in (usage, quota)):
            raise IngestionError('incomplete_search')
        counters[name] = dict(usage=usage, quota=quota)
        if usage is None or quota is None and name in CAPACITY_FIELDS:
            missing.append(name)
        elif quota is not None and usage >= quota:
            exhausted.append(name)
    return dict(counters=counters, missing=missing, exhausted=exhausted,
                status='full' if exhausted else 'unknown' if missing else 'available')


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def upload_delay(headers, attempt, *, embedding=False):
    failure = 'embedding_throttled' if embedding else 'index_retry_limit'
    delay = 2**attempt
    if embedding and not any(name in headers for name in ('retry-after-ms', 'x-ms-retry-after-ms', 'retry-after')):
        return 20 * delay
    try:
        for name in ('retry-after-ms', 'x-ms-retry-after-ms'):
            if name in headers:
                delay = max(delay, int(headers[name])/1000)
        if 'retry-after' in headers:
            value = headers['retry-after'].strip()
            wait = int(value) if value.isdecimal() else parsedate_to_datetime(value).timestamp()-time()
            delay = max(delay, wait)
    except (ValueError, TypeError, OverflowError, OSError):
        raise IngestionError(failure) from None
    if delay > 60:
        raise IngestionError(failure)
    return delay


def embedding_batches(records):
    batch, size = [], 0
    for record in records:
        if 'vector' in record:
            continue
        width = len(record['content'].encode('utf-8'))
        if batch and (size + width > EMBEDDING_BATCH_BYTES or len(batch) == 32):
            yield batch
            batch, size = [], 0
        batch.append(record)
        size += width
    if batch:
        yield batch


def pending_uploads(response, documents):
    if response.status_code in TRANSIENT_UPLOAD:
        return documents
    if response.status_code not in (200, 207):
        raise IngestionError('search_unavailable')
    try:
        body = response.json()
    except ValueError:
        raise IngestionError('partial_index') from None
    if (not isinstance(body, dict) or body.get('error') or '@odata.nextLink' in body
            or not isinstance(body.get('value'), list) or len(body['value']) != len(documents)):
        raise IngestionError('partial_index')
    seen, retry = set(), {}
    for result in body['value']:
        if (not isinstance(result, dict) or not isinstance(result.get('key'), str) or result['key'] not in documents
                or result['key'] in seen or type(result.get('statusCode')) is not int):
            raise IngestionError('partial_index')
        key = result['key']
        seen.add(key)
        if result.get('status') is True and result['statusCode'] in (200, 201) and not result.get('errorMessage'):
            continue
        if result.get('status') is False and result['statusCode'] in TRANSIENT_UPLOAD:
            retry[key] = documents[key]
        else:
            raise IngestionError('partial_index')
    return retry


def empty_grounding(messages):
    if not isinstance(messages, list):
        return False
    for message in messages:
        if (not isinstance(message, dict) or message.get('role', 'assistant') != 'assistant'
                or not isinstance(message.get('content'), list)):
            return False
        for part in message['content']:
            if not isinstance(part, dict) or part.get('type') != 'text' or not isinstance(part.get('text'), str):
                return False
            try:
                if json.loads(part['text']) != []:
                    return False
            except (ValueError, RecursionError):
                return False
    return True


class FoundryIndex:
    def __init__(self, service, resource, *, configuration, writer, reader, embeddings, transport=None,
                 planner='gpt-5.4-mini', embedding='text-embedding-3-large', dimensions=3072):
        if not all(re.fullmatch(r'[a-z0-9][a-z0-9-]{1,62}', name) for name in (service, resource)):
            raise ValueError('Use approved Search and Foundry resource names.')
        clients = [client for client in (configuration, writer, reader) if client is not None]
        if (not clients or len(set(map(id, clients))) != len(clients)
            or (configuration is None) != (reader is None) or (writer is None) != (embeddings is None)):
            raise ValueError('Use separate configuration, ingestion and retrieval credentials.')
        self.offline = isinstance(transport, httpx.MockTransport)
        self.installation = None
        if not self.offline:
            if transport is not None or os.getenv('FDE_RUN_LIVE') != '1':
                raise ValueError('Network Search is unavailable in an offline installation.')
            auth = EnterpriseEntra.from_env()
            self.installation = f'{auth.tenant}:{auth.audience}'
        self.configuration, self.writer, self.reader = configuration, writer, reader
        self.embeddings, self.dimensions = embeddings, dimensions
        self.service = service
        self.resource = f'https://{resource}.openai.azure.com'
        self.planner, self.embedding = planner, embedding
        self.client = httpx.AsyncClient(base_url=f'https://{service}.search.windows.net', transport=transport,
                        follow_redirects=False, trust_env=False, timeout=30)

    async def _send(self, identity, method, path, *, body=None, creating=False, etag=None, version=SEARCH_VERSION, authorize=None):
        if identity is None:
            raise IngestionError('search_identity_unavailable')
        if method == 'POST' and path.endswith('/retrieve') and not self.offline and authorize is None:
            raise IngestionError('source_access_required')
        if version != SEARCH_VERSION and not (version == PREVIEW_VERSION and (
                method in ('GET', 'PUT', 'DELETE') and identity is self.configuration or
                method == 'POST' and path.endswith(('/retrieve', '/docs/search')) and identity is self.reader)):
            raise IngestionError('preview_operation_not_allowed')
        token = await identity.get_token(SEARCH_SCOPE)
        headers = {'Authorization': f'Bearer {token.token}', 'x-ms-client-request-id': str(uuid4())}
        if creating:
            headers['If-None-Match'] = '*'
        if method == 'DELETE' or method == 'PUT' and not creating:
            if not etag or etag == '*':
                raise IngestionError('search_version_required')
            headers['If-Match'] = etag
        if authorize is not None:
            await authorize()
        options = dict(timeout=RETRIEVE_SECONDS+15) if path.endswith('/retrieve') else {}
        return await self.client.request(method, path, headers=headers, params={'api-version': version}, json=body, **options)

    async def request(self, identity, method, path, *, body=None, creating=False, etag=None, version=SEARCH_VERSION, authorize=None):
        response = await self._send(identity, method, path, body=body, creating=creating, etag=etag, version=version, authorize=authorize)
        if response.status_code == 404 and method == 'GET':
            return None
        if response.status_code not in ((200, 201, 204) if method in ('PUT', 'DELETE') else (200,)):
            events.warning('search stage=request operation=%s status=%s', path.rsplit('/', 1)[-1].split('(')[0], response.status_code)
            raise IngestionError('search_unavailable')
        result = response.json() if response.content else {}
        if not isinstance(result, dict) or result.get('error') or result.get('@odata.nextLink'):
            raise IngestionError('incomplete_search')
        if method == 'GET' and response.headers.get('etag'):
            if '@odata.etag' in result and result['@odata.etag'] != response.headers['etag']:
                raise IngestionError('incomplete_search')
            result.setdefault('@odata.etag', response.headers['etag'])
        return result

    async def capacity(self):
        return service_capacity(await self.request(self.configuration, 'GET', '/servicestats'))

    def definitions(self, scope):
        if self.installation is not None and scope.installation != self.installation:
            raise IngestionError('invalid_scope')
        name = scope.name
        fields = [dict(name='id', type='Edm.String', key=True, filterable=True),
                  dict(name='content', type='Edm.String', searchable=True),
                  dict(name='version', type='Edm.Int32', filterable=True),
                  dict(name='position', type='Edm.Int32'), dict(name='generated', type='Edm.Boolean')]
        fields.extend(dict(name=key, type='Edm.String', filterable=True, searchable=False)
                      for key in ('scope', 'source', 'acl', 'location', 'kind', 'digest'))
        fields.append(dict(name='vector', type='Collection(Edm.Single)', searchable=True, retrievable=False,
                           dimensions=self.dimensions, vectorSearchProfile='fde'))
        vectorizer = dict(name='query', kind='azureOpenAI', azureOpenAIParameters=dict(
            resourceUri=self.resource, deploymentId=self.embedding, modelName='text-embedding-3-large'))
        index = dict(name=name, fields=fields, vectorSearch=dict(algorithms=[dict(name='graph', kind='hnsw')],
                     profiles=[dict(name='fde', algorithm='graph', vectorizer='query')], vectorizers=[vectorizer]),
                     semantic=dict(defaultConfiguration='fde', configurations=[dict(name='fde', prioritizedFields=dict(
                         prioritizedContentFields=[dict(fieldName='content')]))]))
        source = dict(name=name, kind='searchIndex', searchIndexParameters=dict(searchIndexName=name,
                      semanticConfigurationName='fde', sourceDataFields=[dict(name=key) for key in
                          ('id', 'source', 'scope', 'acl', 'version', 'digest', 'position', 'content')]))
        base = dict(name=name, knowledgeSources=[dict(name=name)], models=[dict(kind='azureOpenAI',
                    azureOpenAIParameters=dict(resourceUri=self.resource, deploymentId=self.planner, modelName='gpt-5.4-mini'))],
                    retrievalReasoningEffort=dict(kind='medium'), outputMode='extractiveData')
        return [('indexes', index), ('knowledgesources', source), ('knowledgebases', base)]

    async def definition(self, kind, expected, *, create, retiring=False, optional=False, authorize=None):
        path = f"/{kind}('{expected['name']}')"
        actual = await self.request(self.configuration, 'GET', path)
        if actual is None and (retiring or optional):
            return
        if actual is None and create:
            await self.request(self.configuration, 'PUT', path, body=expected, creating=True, authorize=authorize)
            actual = await self.request(self.configuration, 'GET', path)

        def matches(value, contract, field=None):
            if field == 'resourceUri':
                return isinstance(value, str) and value.removesuffix('/') == contract
            if isinstance(contract, dict):
                if not isinstance(value, dict):
                    return False
                if field == 'azureOpenAIParameters' and (value.get('apiKey') is not None or value.get('authIdentity') is not None):
                    return False
                return all(matches(value.get(key), item, key) for key, item in contract.items())
            if isinstance(contract, list):
                return isinstance(value, list) and len(value) == len(contract) and all(map(matches, value, contract))
            return type(value) is type(contract) and value == contract

        if actual is not None and not actual.get('name'):
            raise IngestionError('incomplete_search')
        # Libraries published before the medium default keep a stored low effort; each request overrides it.
        if kind == 'knowledgebases' and (actual or {}).get('retrievalReasoningEffort') == dict(kind='low'):
            expected = dict(expected, retrievalReasoningEffort=dict(kind='low'))
        if (not matches(actual, expected) or actual.get('retrievalInstructions') or actual.get('answerInstructions')
                or actual.get('permissionFilterOption') == 'enabled' or actual.get('purviewEnabled')
                or any((actual.get('searchIndexParameters') or {}).get(key) for key in ('baseFilter', 'searchFields', 'queryHints'))):
            raise IngestionError('search_binding_changed')
        if retiring:
            await self.request(self.configuration, 'DELETE', path, etag=actual.get('@odata.etag'))
            if await self.request(self.configuration, 'GET', path) is not None:
                raise IngestionError('search_cleanup_incomplete')
        return actual

    async def inspect_index(self, scope):
        return await self.definition(*self.definitions(scope)[0], create=False)

    async def inspect_binding(self, scope):
        for kind, expected in reversed(self.definitions(scope)):
            await self.definition(kind, expected, create=False)

    async def retire(self, scope):
        for kind, expected in reversed(self.definitions(scope)):
            await self.definition(kind, expected, create=False, retiring=True)

    async def prepare(self, scope, *, authorize=None):
        index, source, base = self.definitions(scope)
        for item in (base, source):
            await self.definition(*item, create=False, optional=True)
        await self.definition(*index, create=True, authorize=authorize)

    async def bind(self, scope, *, authorize=None):
        for item in self.definitions(scope)[1:]:
            await self.definition(*item, create=True, authorize=authorize)

    async def vectorize(self, records, *, authorize=None):
        for batch in embedding_batches(records):
            for attempt in range(3):
                if authorize is not None:
                    await authorize()
                try:
                    result = await self.embeddings.create(input=[item['content'] for item in batch], model=self.embedding,
                                                          dimensions=self.dimensions, encoding_format='float')
                    break
                except RateLimitError as error:
                    if attempt == 2:
                        raise IngestionError('embedding_throttled') from None
                    delay = upload_delay(error.response.headers, attempt, embedding=True)
                    events.warning('publication stage=embedding status=retrying http_status=429 delay_seconds=%.3f', delay)
                    await asyncio.sleep(delay)
                except APIStatusError as error:
                    code = error.status_code
                    events.warning('publication stage=embedding status=rejected http_status=%d', code)
                    if code in (401, 403):
                        raise IngestionError('embedding_access') from None
                    if code == 404:
                        raise IngestionError('embedding_deployment') from None
                    raise IngestionError('embedding_rejected' if 400 <= code < 500 else 'embedding_unavailable') from None
                except ClientAuthenticationError:
                    raise IngestionError('embedding_access') from None
                except (APIError, httpx.RequestError):
                    raise IngestionError('embedding_unavailable') from None
            data = getattr(result, 'data', None)
            if not isinstance(data, list) or len(data) != len(batch):
                raise IngestionError('incomplete_embeddings')
            vectors = {item.index: getattr(item, 'embedding', None) for item in data if type(getattr(item, 'index', None)) is int}
            if set(vectors) != set(range(len(batch))):
                raise IngestionError('incomplete_embeddings')
            for number, item in enumerate(batch):
                item['vector'] = vectors[number]
        for item in records:
            vector = item['vector']
            if (not isinstance(vector, list) or len(vector) != self.dimensions
                    or not all(type(value) in (int, float) and math.isfinite(value) for value in vector)):
                raise IngestionError('incomplete_embeddings')

    async def publish(self, scope, records):
        self.validate_records(scope, records)
        await self.prepare(scope)
        await self.write_documents(scope, records)
        await self.bind(scope)
        return len(records)

    def validate_records(self, scope, records):
        if self.installation is not None and scope.installation != self.installation:
            raise IngestionError('invalid_scope')
        if not records or any(item['scope'] != scope.name or item['acl'] != scope.acl or item['source'] != scope.source
                              or item['version'] != scope.version for item in records):
            raise IngestionError('invalid_scope')
        if (any(not isinstance(item.get('id'), str) or not item['id'] for item in records)
                or len({item['id'] for item in records}) != len(records)):
            raise IngestionError('invalid_document_keys')

    async def write_documents(self, scope, records, *, authorize=None):
        self.validate_records(scope, records)
        if self.writer is None:
            raise IngestionError('search_identity_unavailable')
        for start in range(0, len(records), 32):
            batch = records[start:start + 32]
            await self.vectorize(batch, authorize=authorize)
            documents = {record['id']:{**record, '@search.action':'upload'} for record in batch}
            for attempt in range(3):
                try:
                    response = await self._send(self.writer, 'POST', f"/indexes('{scope.name}')/docs/search.index",
                                                body=dict(value=list(documents.values())), authorize=authorize)
                except ClientAuthenticationError:
                    raise IngestionError('search_identity_unavailable') from None
                except httpx.RequestError:
                    raise IngestionError('search_upload_unconfirmed') from None
                if response.status_code in (401, 403):
                    raise IngestionError('search_write_access')
                documents = pending_uploads(response, documents)
                if not documents:
                    break
                if attempt == 2:
                    raise IngestionError('index_retry_limit')
                await asyncio.sleep(upload_delay(response.headers, attempt))
        return len(records)

    async def verify_documents(self, scope, records, *, authorize=None):
        self.validate_records(scope, records)
        fields = ('id', 'scope', 'source', 'version', 'acl', 'position', 'digest')
        if not all(re.fullmatch('[a-f0-9]{64}', record['id']) for record in records):
            raise IngestionError('invalid_document_keys')
        restriction = (f'scope eq {literal(scope.name)} and source eq {literal(scope.source)} and '
                       f'version eq {scope.version} and acl eq {literal(scope.acl)}')
        for start in range(0, len(records), 1000):
            batch = records[start:start+1000]
            expected = {item['id']:tuple(item[field] for field in fields) for item in batch}
            query = dict(search='*', top=len(batch), select=','.join(fields), minimumCoverage=100,
                         filter=restriction+f" and search.in(id, '{','.join(expected)}', ',')")
            for attempt in range(3):
                response = await self.request(self.reader, 'POST', f'/indexes/{scope.name}/docs/search', body=query, authorize=authorize)
                hits = response.get('value')
                if (not isinstance(hits, list) or response.get('@search.nextPageParameters')
                        or response.get('@search.coverage', 100) != 100 or len(hits) > len(expected)):
                    raise IngestionError('incomplete_search')
                seen = set()
                for item in hits:
                    key = item.get('id')
                    if (key in seen or expected.get(key) != tuple(item.get(field) for field in fields)
                            or type(item['position']) is not int or type(item['version']) is not int):
                        raise IngestionError('index_readback_mismatch')
                    seen.add(key)
                if seen == expected.keys():
                    break
                if attempt == 2:
                    raise IngestionError('partial_index')
                await asyncio.sleep(2**attempt)
        return len(records)

    async def search(self, scope, question, *, acl, source, method, authorize=None):
        """Query the library index directly: exact keywords, semantic hybrid, or passages sampled across topics."""
        if method not in ('keyword', 'hybrid', 'topic'):
            raise IngestionError('invalid_search_method')
        await self.inspect_index(scope)
        fields = dict(scope=scope.name, source=source, version=scope.version, acl=acl)
        top = 10 if method == 'topic' else 5
        body = dict(top=top, select='id,'+','.join(fields), filter=(
            f'scope eq {literal(scope.name)} and source eq {literal(source)} and '
            f'version eq {scope.version} and acl eq {literal(acl)}'))
        if method != 'topic':
            body.update(search=re.sub(r'([+|"()*~\\]|(?<!\S)-)', r'\\\1', question), searchFields='content', queryType='simple')
        if method != 'keyword':
            vector = dict(kind='text', text=question, fields='vector', k=50)
            if method == 'topic':
                vector.update(k=top, topicGraph=dict(kind='diverse', diversityFactor=0.3, minDiversityPoolSize=1000))
            else:
                body.update(search=question, queryType='semantic', semanticConfiguration='fde')
            body['vectorQueries'] = [vector]
        result = await self.request(self.reader, 'POST', f'/indexes/{scope.name}/docs/search', body=body, authorize=authorize,
                                    version=PREVIEW_VERSION if method == 'topic' else SEARCH_VERSION)
        hits = result.get('value')
        if not isinstance(hits, list) or len(hits) > top:
            raise IngestionError('incomplete_search')
        for item in hits:
            if not isinstance(item.get('id'), str) or any(item.get(name) != value for name, value in fields.items()):
                raise IngestionError('unverified_reference')
        return list(dict.fromkeys(item['id'] for item in hits))

    async def retrieve(self, scope, question, *, acl, source, authorize=None, probe_id=None):
        await self.inspect_binding(scope)
        restriction = (f'scope eq {literal(scope.name)} and source eq {literal(source)} and '
                       f'version eq {scope.version} and acl eq {literal(acl)}')
        params = dict(knowledgeSourceName=scope.name, kind='searchIndex', filterAddOn=restriction,
                      alwaysQuerySource=True, failOnError=True, includeReferences=True, includeReferenceSourceData=True)
        body = dict(outputMode='extractiveData', includeActivity=True, maxRuntimeInSeconds=RETRIEVE_SECONDS,
                    maxOutputDocuments=5, maxOutputSizeInTokens=5000, knowledgeSourceParams=[params])
        if probe_id is not None:
            if not re.fullmatch('[a-f0-9]{64}', probe_id) or not question.strip():
                raise IngestionError('verification_failed')
            params.update(filterAddOn=restriction+f' and id eq {literal(probe_id)}', rerankerThreshold=0)
            body.update(intents=[dict(type='semantic', search=question)], retrievalReasoningEffort=dict(kind='minimal'))
        else:
            body.update(messages=[dict(role='user', content=[dict(type='text', text=question)])],
                        retrievalReasoningEffort=dict(kind='medium'))
        data = await self.request(self.reader, 'POST', f"/knowledgebases('{scope.name}')/retrieve", body=body, authorize=authorize)
        activity = data.get('activity')
        if (not isinstance(activity, list) or data.get('warnings') or (data.get('metadata') or {}).get('responseSensitivityLabelInfo')):
            raise IngestionError('unverified_search_activity')
        seen, steps = set(), {}
        planned = False
        for item in activity:
            if (not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] < 0 or item['id'] in seen
                    or item.get('type') not in ('searchIndex', 'modelQueryPlanning', 'agenticReasoning')
                    or item.get('error') or item.get('warning') or item.get('knowledgeSourceName') not in (None, scope.name)):
                raise IngestionError('unverified_search_activity')
            seen.add(item['id'])
            if item['type'] == 'modelQueryPlanning':
                planned = True
            if item['type'] == 'searchIndex':
                count = item.get('count')
                if (item.get('knowledgeSourceName') != scope.name or count is not None and (type(count) is not int or count < 0)):
                    raise IngestionError('unverified_search_activity')
                steps[item['id']] = count
        if not steps or probe_id is None and not planned:
            raise IngestionError('unverified_search_activity')
        references = data.get('references')
        if references is None or references == []:
            if all(count == 0 for count in steps.values()) and empty_grounding(data.get('response')):
                return []
            raise IngestionError('unverified_empty_search')
        if not isinstance(references, list):
            raise IngestionError('unverified_reference')
        hits = []
        for reference in references:
            if not isinstance(reference, dict) or not isinstance(reference.get('sourceData'), dict):
                raise IngestionError('unverified_reference')
            fields = reference['sourceData']
            step = reference.get('activitySource')
            if (reference.get('type') != 'searchIndex' or type(step) is not int or step not in steps or steps[step] == 0
                    or reference.get('sensitivityLabelInfo') or reference.get('searchSensitivityLabelInfo')
                    or not isinstance(fields.get('id'), str) or not fields['id'] or type(fields.get('version')) is not int
                    or probe_id is not None and fields['id'] != probe_id
                    or reference.get('docKey') != fields['id'] or fields.get('scope') != scope.name
                    or fields.get('acl') != acl or fields.get('source') != source or fields.get('version') != scope.version):
                raise IngestionError('unverified_reference')
            hits.append(fields['id'])
        return list(dict.fromkeys(hits))[:5]

    async def close(self):
        await self.client.aclose()