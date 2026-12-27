"""Azure ingestion and verification use separate managed identities and no browser tokens."""

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import asdict
from time import time
from uuid import uuid4

from fastapi import HTTPException

from . import indexing, repo_graph
from .azure_catalog import conflict, invalidate, personal_repository, verified_copy
from .external import UNSAFE_TEXT
from .foundry_index import upload_delay
from .graph_checks import (available_graphs, graph_binding, graph_container, graph_review, text_archive,
                           text_manifest, topic_comparison)
from .graphs import BUILD_SECONDS, ENTITY_SECONDS
from .identity import EnterpriseEntra
from .ingestion import AnalysisThrottled, DOCUMENT_SEARCH, IMAGE_SEARCH, IMAGES, IngestionError, MAX_FOLDER_BYTES, MAX_UPLOAD_BYTES, check_signature, screen_file
from .library import Library, unavailable
from .runtime import now
from .structured import column_total


MAX_ANALYSIS = 48 * 1024 * 1024
DISPATCH_SECONDS = 120
MAX_DISPATCH_ATTEMPTS = 3
events = logging.getLogger('fde.publication')
WORKER_REASONS = frozenset({
    'analysis_access', 'analysis_capacity', 'analysis_configuration', 'analysis_failed', 'analyzer_unavailable',
    'analysis_throttled', 'analysis_poll_throttled', 'analysis_rejected', 'analysis_timeout', 'analysis_unavailable',
    'catalog_unavailable', 'catalog_write_failed', 'clearance_required', 'content_mismatch', 'empty_analysis',
    'embedding_access', 'embedding_deployment', 'embedding_rejected', 'embedding_throttled', 'embedding_unavailable',
    'incomplete_analysis', 'incomplete_chunk', 'incomplete_embeddings', 'index_capacity', 'index_retry_limit',
    'invalid_analysis', 'invalid_copy', 'invalid_csv', 'invalid_document_keys', 'invalid_evidence', 'invalid_file',
    'invalid_image', 'invalid_office', 'invalid_page_reference', 'invalid_scope', 'original_read_failed',
    'partial_index', 'pdf_invalid', 'pdf_protected', 'pdf_too_large', 'publication_timeout', 'search_identity_unavailable',
    'search_unavailable', 'search_upload_unconfirmed', 'search_write_access', 'unexpected_analysis',
})
RETRIEVAL_FAILURES = frozenset({
    'retrieval_not_verified', 'retrieval_failed', 'probe_no_terms', 'probe_passage_missing',
    'probe_source_failed', 'probe_audience_failed', 'unverified_empty_search',
    'unverified_search_activity', 'unverified_reference',
})


def active(catalog, state, job, stages, *, lease=None):
    row = next((item for item in state['sources'].values() if item.get('job') == job), None)
    if (not job or not row or row['status'] not in stages
            or lease is not None and (row.get('lease') != lease or time() >= min(lease, row['deadline']))
            or row['audience'] == 'personal' and not state['policy']['personal_sources']
            or not catalog.files_eligible(row)):
        raise conflict()
    if row['status'] == 'Verifying' and time() >= row['deadline']:
        raise IngestionError('publication_timeout')
    scope = catalog.scope(row)
    if scope.name != row['index']:
        raise conflict()
    return row, scope


def fail(catalog, job, reason, *, lease=None, stage='queue', position=None):
    with catalog.transaction(write=True) as state:
        row = next((item for item in state['sources'].values() if item.get('job') == job), None)
        if not job or not row:
            return
        if lease is not None and (row.get('lease') != lease or row['status'] == 'Verifying'):
            return
        if reason in ('retry_limit', 'queue_unavailable', 'publication_failed') and (
                row['status'] == 'Verifying' or row.get('lease', 0) > time()):
            return
        row.pop('dispatch', None)
        row.update(status='Processing failed', revision=row['revision']+1, job=None, last_success=None)
        row['files'][position if position is not None else 0]['reason'] = reason
        if position is not None:
            row['failed_position'] = position
    events.warning('publication stage=%s status=failed reason=%s', stage, reason)


def snapshot(analysis, row, scope):
    raw = analysis.read(row['analysis'], MAX_ANALYSIS)
    saved = json.loads(raw)
    if saved.get('scope') != scope.name or len(row['files']) != len(saved['files']):
        raise IngestionError('invalid_evidence')
    records = []
    for entry, evidence in zip(row['files'], saved['files']):
        if evidence['digest'] != entry['digest'] or not verified_copy(entry, scope.version):
            raise IngestionError('content_mismatch')
        records.extend(indexing.documents(scope, entry, evidence))
        if len(records) > indexing.MAX_CHUNKS:
            raise IngestionError('index_capacity')
    return saved, records


class IngestionWorker:
    def __init__(self, catalog, analysis, index, analyzer_factory, topic, *, graphs=None, entity=False):
        self.catalog, self.analysis, self.index = catalog, analysis, index
        self.graphs, self.entity = graphs, entity
        self.analyzer_factory, self.topic = analyzer_factory, topic
        self.repository_images = asyncio.Semaphore(1)
        self.polled = {}
        self.busy_until = 0

    async def heartbeat(self):
        async def supported(name):
            try:
                async with asyncio.timeout(15):
                    await self.analyzer_factory(None).verify_models(name)
                return True
            except Exception:
                return False

        documents, photos = await asyncio.gather(supported(DOCUMENT_SEARCH), supported(IMAGE_SEARCH))
        busy = self.busy_until > time()
        ingestion = busy or time()-self.polled.get('ingestion', 0) < 90
        await asyncio.to_thread(self.catalog.store.report_worker, self.catalog.worker_key,
                                ingestion=ingestion, busy=busy,
                                receipts=time()-self.polled.get('scan-results', 0) < 90,
                                documents=documents, photos=photos)
        events.info('heartbeat ingestion=%s busy=%s documents=%s photos=%s', ingestion, busy, documents, photos)

    def claim(self, job):
        with self.catalog.transaction(write=True) as state:
            row, scope = active(self.catalog, state, job, ('Analyzing', 'Indexing'))
            if time() >= row['deadline']:
                raise IngestionError('publication_timeout')
            if row.get('lease', 0) > time():
                raise conflict()
            row.pop('dispatch', None)
            row['lease'] = int(time()) + 900
            return row, scope

    def reserve_analysis(self, job, size, lease):
        with self.catalog.transaction(write=True) as state:
            row, scope = active(self.catalog, state, job, ('Analyzing',), lease=lease)
            return self.analysis.reserve(state, row['id'], scope.version, [size])

    def check_indexing(self, job, expected, lease):
        with self.catalog.transaction() as state:
            _, scope = active(self.catalog, state, job, ('Indexing',), lease=lease)
            if scope != expected:
                raise conflict()

    def stage(self, job, status, *, expected_lease, transfer=None, **changes):
        with self.catalog.transaction(write=True) as state:
            row, _ = active(self.catalog, state, job, ('Analyzing', 'Indexing'), lease=expected_lease)
            if transfer:
                self.analysis.commit(state, transfer, [changes['analysis']])
            row.update(status=status, revision=row['revision']+1, **changes)

    async def extract(self, row, scope, entry):
        def check(data):
            with self.catalog.transaction() as state:
                current, current_scope = active(self.catalog, state, row['job'], ('Analyzing',), lease=row['lease'])
                item = current['files'][entry['position']]
                return (current_scope == scope and item['copy'] == entry['copy']
                        and hashlib.sha256(data).hexdigest() == item['digest'])

        async def scan(data):
            return await asyncio.to_thread(check, data)

        try:
            original = await asyncio.to_thread(self.catalog.originals.read, entry['copy'], MAX_UPLOAD_BYTES)
        except IngestionError:
            raise
        except Exception:
            raise IngestionError('original_read_failed') from None
        if row['provider'] == 'github':
            if not await scan(original) or not re.fullmatch('[a-f0-9]{40}', entry.get('commit') or ''):
                raise IngestionError('clearance_required')
            if entry['path'].lower().endswith(tuple(IMAGES)):
                async with self.repository_images:
                    for attempt in range(3):
                        if not await scan(original):
                            raise IngestionError('clearance_required')
                        try:
                            evidence = await indexing.extract(self.analyzer_factory(scan), scope, dict(entry, original=original),
                                                              scan_required=self.catalog.scan_required)
                            return dict(evidence, digest=entry['digest'], revision_commit=entry['commit'])
                        except AnalysisThrottled as error:
                            if attempt == 2:
                                raise
                            try:
                                delay = max(20 * 2**attempt, upload_delay(error.headers, attempt))
                            except IngestionError:
                                raise error from None
                            if time()+delay >= min(row['lease'], row['deadline']):
                                raise
                            events.warning('publication stage=extraction status=retrying reason=analysis_throttled delay_seconds=%.3f', delay)
                            await asyncio.sleep(delay)
            if entry['path'].lower().endswith('.drawio'):
                pages = await asyncio.to_thread(repo_graph.diagram_pages, original)
                if any(UNSAFE_TEXT.search(page['text']) for page in pages):
                    raise IngestionError('restricted_repository_content')
                return dict(digest=entry['digest'], analyzer='drawio', api_version='v1', revision_commit=entry['commit'],
                            diagram_pages=pages, tables=[], contents=[])
            return dict(digest=entry['digest'], analyzer='github-declaration', api_version='v1',
                        commit=entry['commit'], text=original.decode('utf-8'), redacted=bool(entry.get('original_blob')),
                        tables=[], contents=[])
        if entry['path'].lower().endswith('.csv'):
            await screen_file(entry['path'], original, scan)
        analyzer = self.analyzer_factory(scan)
        result = await indexing.extract(analyzer, scope, dict(entry, original=original), scan_required=self.catalog.scan_required)
        return dict(result, digest=entry['digest'])

    async def process(self, job):
        if not job or not re.fullmatch('[0-9a-f]{32}', job):
            return
        try:
            row, scope = await asyncio.to_thread(self.claim, job)
        except IngestionError as error:
            if str(error) != 'publication_timeout':
                raise
            await asyncio.to_thread(fail, self.catalog, job, 'publication_timeout')
            return
        except HTTPException:
            with self.catalog.transaction() as state:
                if any(row.get('job') == job and row['status'] in ('Analyzing', 'Indexing') for row in state['sources'].values()):
                    raise
            return
        lease = row['lease']
        self.busy_until = lease
        stage = 'extraction'
        failed_position = None
        try:
            async with asyncio.timeout(840):
                if not row.get('analysis'):
                    events.info('publication stage=extraction status=started')
                    files = []
                    if row['provider'] == 'github':
                        for offset in range(0, len(row['files']), 3):
                            batch = row['files'][offset:offset+3]
                            results = await asyncio.gather(*(self.extract(row, scope, entry) for entry in batch),
                                                           return_exceptions=True)
                            for entry, result in zip(batch, results, strict=True):
                                if isinstance(result, BaseException):
                                    failed_position = entry['position']
                                    raise result
                                files.append(result)
                    else:
                        files = [await self.extract(row, scope, entry) for entry in row['files']]
                    saved = dict(scope=scope.name, files=files)
                    if row['provider'] == 'github':
                        try:
                            graph = await asyncio.to_thread(repo_graph.build, scope, row['files'], files)
                            if graph and graph['links']:
                                saved['graphify'] = graph
                                events.info('publication stage=graphify links=%d', len(graph['links']))
                        except Exception:
                            events.warning('publication stage=graphify status=unavailable')
                    stage = 'analysis_store'
                    payload = json.dumps(saved, allow_nan=False, separators=(',', ':')).encode()
                    if len(payload) > MAX_ANALYSIS and saved.pop('graphify', None):
                        events.warning('publication stage=graphify status=capacity')
                        payload = json.dumps(saved, allow_nan=False, separators=(',', ':')).encode()
                    if len(payload) > MAX_ANALYSIS:
                        raise IngestionError('analysis_capacity')
                    transfer = await asyncio.to_thread(self.reserve_analysis, job, len(payload), lease)
                    ref = await asyncio.to_thread(self.analysis.store, row['id'], scope.version, payload, transfer=transfer)
                    try:
                        await asyncio.to_thread(self.stage, job, 'Indexing', expected_lease=lease, transfer=transfer, analysis=ref)
                    except HTTPException:
                        await asyncio.to_thread(self.analysis.discard, self.catalog, transfer)
                        raise
                    row['analysis'] = ref
                else:
                    await asyncio.to_thread(self.stage, job, 'Indexing', expected_lease=lease)
                stage = 'passage_build'
                events.info('publication stage=passage_build status=started')
                _, records = await asyncio.to_thread(snapshot, self.analysis, row, scope)

                async def authorize():
                    await asyncio.to_thread(self.check_indexing, job, scope, lease)

                stage = 'index_write'
                events.info('publication stage=index_write status=started')
                if await self.index.write_documents(scope, records, authorize=authorize) != len(records):
                    raise IngestionError('partial_index')
                built = None
                if self.graphs and lease - time() > BUILD_SECONDS + 90:
                    built = await self.graphs.build(scope, records, entity=self.entity, authorize=authorize)
                stage = 'verification_handoff'
                await asyncio.to_thread(self.stage, job, 'Verifying', expected_lease=lease, lease=0, graphs=built)
                events.info('publication stage=verification_handoff status=complete')
        except Exception as error:
            code = str(error) if isinstance(error, IngestionError) else ''
            reason = code if code in WORKER_REASONS else stage + '_failed'
            if reason.startswith('embedding_') or reason == 'incomplete_embeddings':
                stage = 'embedding'
            await asyncio.to_thread(fail, self.catalog, job, reason, lease=lease, stage=stage, position=failed_position)
        finally:
            self.busy_until = 0

    def purge_analysis(self):
        with self.catalog.transaction() as state:
            item = self.catalog.next_cleanup(state, analysis=True)
            expired = self.analysis.expired(state)
        if item:
            ref = item['analysis']
            try:
                if not ref['key'].startswith(f"{item['id']}/{item['version']}/"):
                    raise IngestionError('invalid_retirement')
                self.analysis.remove(ref)
                if self.graphs and self.entity and item['index']:
                    self.graphs.remove(item['index'])
            except Exception:
                self.catalog.defer_cleanup(item)
                raise
            with self.catalog.transaction(write=True) as state:
                if item in state['retired']:
                    state['retired'][state['retired'].index(item)].update(analysis=None, attempts=0, retry_after=0)
        if expired:
            self.analysis.discard(self.catalog, expired)

    async def consume(self, queue):
        if queue == 'scan-results' and not self.catalog.scan_required:
            return False
        store = self.catalog.store
        message = await asyncio.to_thread(store.receive, queue)
        self.polled[queue] = time()
        if message is None:
            return False
        _, _, _, body, attempts = message
        if queue == 'scan-results':
            try:
                matched = await asyncio.to_thread(self.catalog.record_event, body, self.topic)
                if matched is None or not matched and attempts < 12:
                    return False
            except IngestionError as error:
                if str(error) != 'unexpected_scan_source' or attempts < 3:
                    raise
        elif attempts > 3:
            await asyncio.to_thread(fail, self.catalog, body, 'retry_limit')
        else:
            await self.process(body)
        await asyncio.to_thread(store.acknowledge, message)
        return True


class AzureLibrary:
    def __init__(self, catalog, analysis, index, *, graphs=None, handoffs=None, managed=None, router=None):
        self.catalog, self.analysis, self.index = catalog, analysis, index
        self.graphs = graphs
        self.managed, self.router = managed, router
        self.entity_checks = {}
        self.handoffs = handoffs or {}
        self.groups = catalog.groups
        self.queries = asyncio.Semaphore(3)
        self.definitions = asyncio.Lock()

    def pending(self):
        with self.catalog.transaction() as state:
            work = [(row['job'], row['status'], row['deadline'], row.get('dispatch'))
                    for row in state['sources'].values() if row.get('job')]
            return work, self.catalog.next_cleanup(state, analysis=False), self.catalog.originals.expired(state)

    async def maintain(self):
        work, retired, expired = await asyncio.to_thread(self.pending)
        for job, status, deadline, dispatch in work:
            if time() >= deadline:
                await asyncio.to_thread(fail, self.catalog, job, 'publication_timeout')
            elif status == 'Verifying':
                await self.verify_job(job)
            elif dispatch and dispatch['after'] <= time():
                async with self.definitions:
                    try:
                        scope = await asyncio.to_thread(self.reserve_dispatch, job)
                    except HTTPException:
                        continue
                    if scope is None:
                        await asyncio.to_thread(fail, self.catalog, job, 'queue_unavailable')
                    else:
                        await self.dispatch(job, scope)
        if self.managed and self.managed.enabled:
            await self.advance_entities()
        if retired:
            try:
                if retired['index']:
                    scope = indexing.Scope(**retired['scope'])
                    if (scope.installation != self.catalog.installation or scope.source != retired['id']
                            or scope.version != retired['version'] or scope.name != retired['index']):
                        raise IngestionError('invalid_retirement')
                    async with self.definitions:
                        if self.managed:
                            await self.managed.retire_entity(scope)
                        await self.index.retire(scope)
                        if self.managed:
                            await self.managed.retire_topics(scope)
                await asyncio.to_thread(self.purge, retired)
            except Exception:
                await asyncio.to_thread(self.catalog.defer_cleanup, retired)
                raise
        if expired:
            await asyncio.to_thread(self.catalog.originals.discard, self.catalog, expired)

    def pending_entities(self):
        with self.catalog.transaction() as state:
            return [(key, self.catalog.scope(row), row['graphs']) for key, row in state['sources'].items()
                    if row['status'] == 'Ready' and (row.get('graphs') or {}).get('entity') == 'building'
                    and self.entity_checks.get(key, 0) <= time()]

    def record_entity(self, key, scope, value):
        with self.catalog.transaction(write=True) as state:
            row = state['sources'].get(key)
            if row and row.get('index') == scope.name and (row.get('graphs') or {}).get('entity') == 'building':
                row['graphs']['entity'] = value

    async def advance_entities(self):
        for key, scope, built in await asyncio.to_thread(self.pending_entities):
            self.entity_checks[key] = time() + 60

            async def authorize():
                with self.catalog.transaction() as state:
                    row = state['sources'].get(key)
                    if not row or row['status'] != 'Ready' or self.catalog.scope(row) != scope:
                        raise conflict()

            result = None
            try:
                async with self.definitions:
                    if time() >= built['until']:
                        raise IngestionError('entity_extraction_failed')
                    if not await self.managed.start_entity(scope, authorize=authorize):
                        result = 'skipped'
                    else:
                        result = await self.managed.finish_entity(scope, built['texts'], authorize=authorize)
            except Exception as error:
                events.warning('publication stage=graph_entity status=%s', 'failed' if isinstance(error, IngestionError) else 'retrying')
                if str(error) == 'entity_extraction_failed':
                    async with self.definitions:
                        await self.managed.retire_entity(scope)
                    result = 'failed'
            if result:
                await asyncio.to_thread(self.record_entity, key, scope, result)
                self.entity_checks.pop(key, None)
                events.info('publication stage=graph_entity status=%s', result if result in ('failed', 'skipped') else 'ready')

    def purge(self, item):
        prefix = f"{item['id']}/{item['version']}/"
        for ref in item['originals']:
            if not ref['key'].startswith(prefix):
                raise IngestionError('invalid_retirement')
            self.catalog.originals.remove(ref)
        with self.catalog.transaction(write=True) as state:
            if item in state['retired']:
                state['retired'].remove(item)

    def reserve(self, key, command):
        with self.catalog.transaction(write=True) as state:
            row = self.catalog.source(state, key, command.revision)
            if (not command.reviewed or row['status'] not in ('Scan complete', 'Ready to process', 'Processing failed')
                    or not self.catalog.files_eligible(row)):
                raise conflict()
            scope = self.catalog.scope(row)
            self.catalog.require_intake(state, row['provider'], row['files'])
            if row['binding']:
                user, _ = self.catalog.access(state)
                if not self.catalog.registry.entitled(row, user):
                    raise unavailable()
            if row.get('index') and row['index'] != scope.name:
                raise conflict()
            verify_only = (row['status'] == 'Processing failed' and row['files'][0].get('reason') in RETRIEVAL_FAILURES
                           and row.get('analysis') and row.get('index') == scope.name and row.get('published_scope') == asdict(scope))
            for entry in row['files']:
                entry.pop('reason', None)
            row.pop('failed_position', None)
            row.update(job=uuid4().hex, status='Verifying' if verify_only else 'Analyzing', revision=row['revision']+1, lease=0,
                       index=scope.name, published_scope=asdict(scope), deadline=int(time())+3600)
            if verify_only:
                row.pop('dispatch', None)
            else:
                row['dispatch'] = dict(attempt=1, after=int(time())+DISPATCH_SECONDS)
            return row['job'], scope, self.catalog.view(row)

    def reserve_dispatch(self, job):
        with self.catalog.transaction(write=True) as state:
            row, scope = active(self.catalog, state, job, ('Analyzing',))
            pending = row.get('dispatch')
            if not pending or pending['after'] > time() or row.get('lease') or time() >= row['deadline']:
                raise conflict()
            if pending['attempt'] >= MAX_DISPATCH_ATTEMPTS:
                return None
            pending.update(attempt=pending['attempt']+1, after=int(time())+DISPATCH_SECONDS)
            return scope

    def deliver(self, job, expected):
        with self.catalog.transaction(write=True) as state:
            row, scope = active(self.catalog, state, job, ('Analyzing',))
            if scope != expected or not row.get('dispatch') or row.get('lease') or time() >= row['deadline']:
                return
            self.catalog.store.send(job)
            row.pop('dispatch')
        events.info('publication stage=queue status=sent')

    async def dispatch(self, job, scope):
        events.info('publication stage=search_setup status=started')
        try:
            await self.index.prepare(scope, authorize=lambda: asyncio.to_thread(self.check_job, job, scope, 'Analyzing'))
        except Exception as error:
            changed = isinstance(error, IngestionError) and str(error) == 'search_binding_changed'
            await asyncio.to_thread(fail, self.catalog, job, 'search_binding_changed' if changed else 'publication_failed',
                                    lease=0, stage='search_setup')
            return False
        if self.managed:
            try:
                await self.managed.prepare(scope, authorize=lambda: asyncio.to_thread(self.check_job, job, scope, 'Analyzing'))
            except Exception:
                events.warning('publication stage=graph_topics status=unavailable')
        try:
            await asyncio.to_thread(self.deliver, job, scope)
        except Exception:
            events.warning('publication stage=queue status=unconfirmed')
        return True

    async def publish(self, key, command):
        async with self.definitions:
            job, scope, result = await asyncio.to_thread(self.reserve, key, command)
            if result['status'] == 'Verifying':
                events.info('publication stage=retrieval status=rechecking')
            elif not await self.dispatch(job, scope):
                raise HTTPException(503, 'Publication is unavailable. Check source status.') from None
        return result

    def verification(self, job):
        with self.catalog.transaction() as state:
            row, scope = active(self.catalog, state, job, ('Verifying',))
        saved, records = snapshot(self.analysis, row, scope)
        return scope, saved['files'], records

    def ready(self, job, metadata, counts, topic=False):
        with self.catalog.transaction(write=True) as state:
            row, scope = active(self.catalog, state, job, ('Verifying',))
            if not all(counts) or len(counts) != len(row['files']):
                raise IngestionError('partial_index')
            receipt = dict(service=self.index.service, index=scope.name, version=scope.version, chunks=counts)
            if row.get('graphs'):
                entity = 'building' if row['graphs']['texts'] and self.managed and self.managed.enabled else None
                row['graphs'].update(topic=topic, entity=entity, until=int(time())+ENTITY_SECONDS)
            row.update(job=None, last_success=now(), revision=row['revision']+1, status='Ready', tables=metadata, receipt=receipt)

    def topics_built(self, job):
        with self.catalog.transaction() as state:
            row, _ = active(self.catalog, state, job, ('Verifying',))
            return bool((row.get('graphs') or {}).get('topics'))

    async def link_topics(self, job, scope, records, authorize):
        if not self.managed or not await asyncio.to_thread(self.topics_built, job):
            return False
        try:
            async with self.definitions, asyncio.timeout(45):
                question = next(item['content'] for item in records if not item['generated'])[:400]
                return await self.managed.link(scope, question, authorize=authorize)
        except Exception:
            events.warning('publication stage=graph_topics status=unavailable')
            return False

    async def verify_job(self, job):
        stage = 'evidence_read'
        events.info('publication stage=evidence_read status=started')
        try:
            async with self.definitions:
                scope, files, records = await asyncio.to_thread(self.verification, job)

                async def authorize():
                    await asyncio.to_thread(self.check_job, job, scope, 'Verifying')

                stage = 'search_binding'
                await self.index.bind(scope, authorize=authorize)
            stage = 'index_readback'
            if await self.index.verify_documents(scope, records, authorize=authorize) != len(records):
                raise IngestionError('partial_index')
            await authorize()
            stage = 'retrieval'
            await Library.verify(self, scope, records, authorize=authorize)
            topic = await self.link_topics(job, scope, records, authorize)
            stage = 'finalization'
            counts = [0]*len(files)
            for record in records:
                counts[record['position']] += 1
            metadata = [dict(position=number, sheet=table['sheet'], warnings=table['warnings'],
                             columns=[cell['value'] for cell in table['rows'][0]['cells']])
                        for number, evidence in enumerate(files) for table in evidence['tables']]
            await asyncio.to_thread(self.ready, job, metadata, counts, topic)
            events.info('publication stage=finalization status=ready')
        except Exception as error:
            code = str(error) if isinstance(error, IngestionError) else ''
            if code in ('partial_index', 'index_readback_mismatch', 'incomplete_search'):
                reason = 'index_readback_failed'
            elif code in ('search_binding_changed', 'publication_timeout') or code in RETRIEVAL_FAILURES:
                reason = code
            elif code == 'verification_failed':
                reason = 'retrieval_not_verified'
            else:
                reason = stage + '_failed'
            await asyncio.to_thread(fail, self.catalog, job, reason, stage=stage)

    def check_job(self, job, expected, stage):
        with self.catalog.transaction() as state:
            row, scope = active(self.catalog, state, job, (stage,))
            if (scope != expected or time() >= row['deadline']
                    or stage == 'Analyzing' and (not row.get('dispatch') or row.get('lease'))):
                raise conflict()

    async def recheck_index(self, user, key, command):
        if not command.reviewed or command.snapshot:
            raise conflict()

        def resolve_source():
            with self.catalog.transaction() as state:
                row, scope = self.catalog.authorized(state, user, key, command.revision)
                if row['owner'] != user.owner:
                    raise unavailable()
                return row, scope

        def finish(reason=None):
            with self.catalog.transaction(write=True) as state:
                row, current = self.catalog.authorized(state, user, key, command.revision)
                if row['owner'] != user.owner or current != scope:
                    raise unavailable()
                if reason is None:
                    checked = now()
                    row['receipt']['checked_at'] = checked
                    return dict(verified=True, index=scope.name, chunks=len(records), checked_at=checked)
                invalidate(state, key)
                row.pop('receipt', None)
                row.update(status='Processing failed', last_success=None, revision=row['revision']+1)
                row['files'][0]['reason'] = reason
                return dict(verified=False)

        async with self.queries:
            row, scope = await asyncio.to_thread(resolve_source)
            try:
                async with asyncio.timeout(50):
                    _, records = await asyncio.to_thread(snapshot, self.analysis, row, scope)
                    await asyncio.to_thread(self.resolve, user, {key:command.revision})
                    await self.index.inspect_binding(scope)
                    verified = await self.index.verify_documents(scope, records, authorize=lambda: asyncio.to_thread(
                        self.resolve, user, {key:command.revision}))
                    if verified != len(records):
                        raise IngestionError('partial_index')
            except IngestionError as error:
                if str(error) not in ('partial_index', 'index_readback_mismatch', 'search_binding_changed'):
                    raise HTTPException(503, 'Index verification unavailable.') from None
                reason = 'search_binding_changed' if str(error) == 'search_binding_changed' else 'index_readback_failed'
                return await asyncio.to_thread(finish, reason)
            except TimeoutError:
                raise HTTPException(503, 'Index verification timed out.') from None
            return await asyncio.to_thread(finish)

    def resolve(self, user, selection):
        with self.catalog.transaction() as state:
            return {key: self.catalog.authorized(state, user, key, revision)[1] for key, revision in selection.items()}

    async def graph_status(self, user, key, revision):
        def read():
            with self.catalog.transaction() as state:
                return self.catalog.authorized(state, user, key, revision)
        row, scope = await asyncio.to_thread(read)
        index = await self.index.inspect_index(scope)
        result = graph_review(scope, row, index, scan_required=self.catalog.scan_required)
        result['modes'] = {}
        available = available_graphs(self.graphs.releases, scope, row) if self.graphs else {}
        operator = EnterpriseEntra.ADMIN in user.roles and row['provider'] == 'folder' and not row['binding']
        if available or operator:
            _, records = await asyncio.to_thread(snapshot, self.analysis, row, scope)
            manifest = text_manifest(records)
            if operator:
                result['corpus'] = dict(binding=result['binding'], manifest=manifest, container=graph_container(result['binding']),
                                        chunks=sum(not item['generated'] for item in records))
                result['can_export'] = self.can_export(user, result['binding'], manifest)
            for mode, release in available.items():
                try:
                    if release.manifest != manifest:
                        raise IngestionError('stale_graph')
                    await self.graphs.check(release)
                    result['modes'][mode] = release.pin
                    result[mode] = []
                except (IngestionError, KeyError, ValueError, TypeError):
                    result[mode] = ['Published graph verification failed.']
        result['enabled'] = bool(result['modes'])
        _, current = await asyncio.to_thread(read)
        if current != scope:
            raise unavailable()
        return result

    def can_export(self, user, binding, manifest):
        grant = self.handoffs.get(binding)
        return bool(grant and EnterpriseEntra.ADMIN in user.roles and grant.manifest == manifest
                    and grant.expires_at > time() and user.owner == f'{self.catalog.installation}:{grant.operator}')

    def graph_archive(self, user, key, request):
        def access():
            if not request.reviewed or not self.can_export(user, request.binding, request.manifest):
                raise unavailable()
            with self.catalog.transaction() as state:
                row, scope = self.catalog.authorized(state, user, key, request.revision)
            if row['provider'] != 'folder' or row['binding'] or graph_binding(scope, row) != request.binding:
                raise unavailable()
            return row, scope

        row, scope = access()
        _, records = snapshot(self.analysis, row, scope)
        if text_manifest(records) != request.manifest:
            raise unavailable()
        archive = text_archive(records)
        access()
        return archive

    def graph_release(self, user, selection, graph):
        if not self.graphs or len(selection) != 1:
            raise unavailable()
        (key, revision), = selection.items()
        with self.catalog.transaction() as state:
            row, scope = self.catalog.authorized(state, user, key, revision)
        try:
            return row, scope, self.graphs.resolve(scope, row, graph.mode, graph.release)
        except IngestionError:
            raise unavailable() from None

    async def check_graph(self, user, selection, graph):
        _, _, release = await asyncio.to_thread(self.graph_release, user, selection, graph)
        try:
            await self.graphs.check(release)
        except Exception:
            raise unavailable() from None
        await asyncio.to_thread(self.graph_release, user, selection, graph)

    async def search_graph(self, user, selection, graph, question):
        row, scope, release = await asyncio.to_thread(self.graph_release, user, selection, graph)
        key, revision = row['id'], row['revision']
        async with self.queries, asyncio.timeout(45):
            _, records = await asyncio.to_thread(snapshot, self.analysis, row, scope)
            result = await self.graphs.retrieve(release, records, question,
                authorize=lambda: asyncio.to_thread(self.graph_release, user, selection, graph))
            await asyncio.to_thread(self.graph_release, user, selection, graph)
            citations = await asyncio.to_thread(self.evidence, user, key, revision, result['chunks'])
        for citation, chunk in zip(citations, result['chunks'], strict=True):
            citation.update(chunk=chunk, retrieval=graph.mode)
        return dict(searched=[key], failed=[], citations=citations, retrieval=graph.mode,
                    elapsed_ms=result['elapsed_ms'], cost_usd=result.get('cost_usd'))

    async def compare_topics(self, user, turn):
        row, scope, release = await asyncio.to_thread(self.graph_release, user, turn.sources, turn.graph)
        await asyncio.to_thread(self.catalog.authorize_retrievals, user, turn.sources)
        question = turn.search_question()
        question_id = indexing.identifier(release.pin, question)
        diverse = dict(question_id=question_id, chunks=[item['chunk'] for item in turn.result['citations']],
                       elapsed_ms=turn.result['elapsed_ms'], cost_usd=turn.result.get('cost_usd'))
        async with self.queries, asyncio.timeout(45):
            _, records = await asyncio.to_thread(snapshot, self.analysis, row, scope)
            baseline = await self.graphs.retrieve(release, records, question, standard=True,
                authorize=lambda: asyncio.to_thread(self.graph_release, user, turn.sources, turn.graph))
        await self.check_graph(user, turn.sources, turn.graph)
        return topic_comparison({item['id']:item for item in records}, dict(baseline, question_id=question_id), diverse)

    def choices(self, user, *, selection=None):
        result = []
        with self.catalog.transaction() as state:
            for key in state['sources']:
                if selection is not None and key not in selection:
                    continue
                try:
                    row, scope = self.catalog.authorized(state, user, key, selection[key] if selection is not None else None)
                except HTTPException:
                    continue
                choice = dict(id=key, name=row['name'], revision=row['revision'], version=scope.version,
                              updated=row['last_success'], audience=row['audience'], tables=row['tables'])
                if self.graphs:
                    releases = available_graphs(self.graphs.releases, scope, row)
                    if releases:
                        choice['graphs'] = {mode: release.pin for mode, release in releases.items()}
                result.append(choice)
        return result

    def original(self, user, key, revision, position):
        with self.catalog.transaction() as state:
            row, scope = self.catalog.authorized(state, user, key, revision)
            if not 0 <= position < len(row['files']):
                raise unavailable()
            entry = row['files'][position]
        data = self.catalog.originals.read(entry['copy'], MAX_UPLOAD_BYTES)
        self.resolve(user, {key: revision})
        return entry['path'], data

    def question_images(self, user, selection):
        documents, images = {}, []
        with self.catalog.transaction() as state:
            for key, revision in selection.items():
                row, scope = self.catalog.authorized(state, user, key, revision)
                for position, entry in enumerate(row['files']):
                    suffix = '.' + entry['path'].rsplit('.', 1)[-1].lower()
                    if suffix not in IMAGES or row['provider'] == 'github':
                        documents[key] = revision
                        continue
                    citation = dict(name=row['name'], source=key, revision=revision, version=scope.version,
                                    path=entry['path'], position=position, updated=row['last_success'],
                                    location='Original image', kind='vision', generated=True, analyzer='Full image')
                    images.append((entry, suffix, citation))
        if len(images) > 10 or sum(entry['size'] for entry, _, _ in images) > MAX_FOLDER_BYTES:
            raise IngestionError('image_question_too_large')
        originals = []
        for entry, suffix, citation in images:
            self.resolve(user, selection)
            data = self.catalog.originals.read(entry['copy'], MAX_UPLOAD_BYTES)
            if len(data) != entry['size'] or hashlib.sha256(data).hexdigest() != entry['digest']:
                raise IngestionError('content_mismatch')
            check_signature(suffix, data)
            originals.append((citation, IMAGES[suffix][0], data))
        if originals:
            self.resolve(user, selection)
        return documents, originals

    def evidence(self, user, key, revision, hits=None, calculation=None, *, expand_code=False, limit=5):
        with self.catalog.transaction() as state:
            row, scope = self.catalog.authorized(state, user, key, revision)
            personal = personal_repository(row)
            repository = self.catalog.registry.approved[row['scope']] if row['provider'] == 'github' and not personal else None
        saved, records = snapshot(self.analysis, row, scope)
        files = saved['files']
        by_id = {record['id']: record for record in records}
        if hits is None:
            hits = [records[0]['id']]
        if not set(hits) <= by_id.keys():
            raise IngestionError('unverified_reference')
        related = set()
        if (repository or personal) and expand_code and not calculation and (graph := saved.get('graphify')):
            if any(entry['commit'] != graph['commit'] for entry in row['files']):
                raise IngestionError('stale_graph')
            hits, related = repo_graph.expand(graph, hits, by_id)
        common = dict(name=row['name'], source=key, version=scope.version, revision=revision, updated=row['last_success'])
        result = []
        if calculation:
            position = calculation.position
            tables = files[position]['tables']
            table = next((item for item in tables if item['sheet'] == calculation.sheet), None)
            if not table:
                raise IngestionError('incomplete_total')
            total = column_total(table, calculation.column, match=calculation.match)
            result.append(dict(common, position=position, path=row['files'][position]['path'], kind='total', generated=False,
                               location=f"{total['sheet']}!{total['cells'][0]} ({total['count']} matching rows)",
                               cells=total['cells'], text=f"Total {total['column']}: {total['value']}"))
        else:
            for hit in hits[:limit]:
                record = by_id[hit]
                position = record['position']
                result.append(dict(common, position=position, path=row['files'][position]['path'], location=record['location'],
                                   kind=record['kind'], generated=record['generated'], text=record['content'],
                                   analyzer=files[position]['analyzer'], api_version=files[position]['api_version']))
                if repository:
                    origin = row['origin'][position]
                    evidence = files[position]
                    commit = evidence.get('revision_commit') or evidence.get('commit')
                    if origin['path'] != result[-1]['path'] or commit != origin['commit']:
                        raise IngestionError('unverified_reference')
                    result[-1]['url'] = repository.permalink(origin, record['location'])
                if personal:
                    result[-1]['analyzer'] = 'Personal GitHub snapshot'
                if hit in related:
                    result[-1]['retrieval'] = 'graphify'
        self.resolve(user, {key: revision})
        return result

    def preview(self, user, key, revision):
        return self.evidence(user, key, revision)[0]

    def search_methods(self, user, selection):
        methods = {}
        with self.catalog.transaction() as state:
            for key, revision in selection.items():
                row, _ = self.catalog.authorized(state, user, key, revision)
                built = (row.get('graphs') or {}) if self.managed else {}
                methods[key] = ['keyword', 'hybrid', 'agentic']
                if built.get('topic'):
                    methods[key].append('topic')
                if built.get('entity') not in (None, 'building', 'failed', 'skipped') and self.managed.enabled:
                    methods[key].append('entity')
        return methods

    async def choose_method(self, question, methods):
        """Return the method and any entity names. Agentic is the default when routing is off, fails or is uncertain."""
        if not self.router:
            return 'agentic', []
        try:
            async with asyncio.timeout(15):
                choice, names = await self.router(question, sorted({name for names in methods.values() for name in names}))
        except Exception:
            events.warning('chat stage=routing status=unavailable')
            return 'agentic', []
        events.info('chat stage=routing method=%s', choice)
        return choice, names

    async def find(self, user, key, revision, scope, question, method, names):
        def authorize():
            return asyncio.to_thread(self.resolve, user, {key: revision})

        async def agentic():
            return await self.index.retrieve(scope, question, acl=scope.acl, source=key, authorize=authorize)

        async def entities():
            def load():
                with self.catalog.transaction() as state:
                    row, _ = self.catalog.authorized(state, user, key, revision)
                return row['graphs']['entity'], snapshot(self.analysis, row, scope)[1]
            graph, records = await asyncio.to_thread(load)
            return await self.managed.entities(scope, graph, records, names, authorize=authorize)

        if method == 'agentic':
            return method, await agentic()
        if method == 'entity':
            # Hybrid search adds direct matches without a second call to the planner model.
            related, passages = await asyncio.gather(entities(), self.index.search(
                scope, question, acl=scope.acl, source=key, method='hybrid', authorize=authorize), return_exceptions=True)
            for item in (related, passages):
                if isinstance(item, HTTPException):
                    raise item
            if related and not isinstance(related, BaseException):
                extra = [] if isinstance(passages, BaseException) else passages
                return method, list(dict.fromkeys([*related[:7], *extra]))[:10]
            reason = (str(related) if isinstance(related, IngestionError) else type(related).__name__
                      if isinstance(related, BaseException) else 'empty')
            events.warning('chat stage=retrieval method=entity status=fallback reason=%s', reason)
            return 'agentic', await agentic()
        try:
            hits = await self.index.search(scope, question, acl=scope.acl, source=key, method=method, authorize=authorize)
            if hits:
                return method, hits
        except HTTPException:
            raise
        except Exception:
            pass
        events.warning('chat stage=retrieval method=%s status=fallback', method)
        return 'agentic', await agentic()

    async def search_knowledge(self, user, selection, question, calculation=None):
        if not selection:
            raise HTTPException(422, 'Choose at least one library.')
        available = await asyncio.to_thread(self.search_methods, user, selection)
        choice, names = ('agentic', []) if calculation else await self.choose_method(question, available)
        used = {}

        async def query(key, revision):
            async with self.queries:
                try:
                    async with asyncio.timeout(150):
                        scopes = await asyncio.to_thread(self.resolve, user, {key: revision})
                        scope = scopes[key]
                        method = choice if choice in available[key] else 'agentic'
                        used[key], hits = await self.find(user, key, revision, scope, question, method, names)
                        total = calculation if calculation and calculation.source == key else None
                        graph = used[key] in ('entity', 'topic')
                        return await asyncio.to_thread(self.evidence, user, key, revision, hits, total,
                                                       expand_code=not graph, limit=10 if graph else 5)
                except HTTPException:
                    raise
                except Exception:
                    return None

        batches = await asyncio.gather(*(query(key, revision) for key, revision in selection.items()))
        await asyncio.to_thread(self.resolve, user, selection)
        failed = [dict(id=key, reason='search_failed') for key, batch in zip(selection, batches) if batch is None]
        return dict(failed=failed, searched=[key for key, batch in zip(selection, batches) if batch is not None],
                    methods={key: [method] for key, method in used.items()},
                    citations=[] if failed else [item for batch in batches for item in batch])