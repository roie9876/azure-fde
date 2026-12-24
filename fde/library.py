"""Enterprise-only publication of immutable, independently permissioned folder versions."""

import asyncio
import hashlib
import json
import logging
import os
import re
from contextvars import Context
from time import time

from fastapi import HTTPException

from . import indexing
from .identity import EnterpriseEntra
from .indexing import Scope
from .ingestion import IngestionError
from .onboarding import UPLOAD, complete, folder_status
from .runtime import now
from .structured import column_total


PROCESSING = ('Analyzing', 'Indexing', 'Verifying')


def unavailable():
    return HTTPException(404, 'Source unavailable.')


class Library:
    def __init__(self, catalog, *, analyzer=None, index=None):
        self.catalog = catalog
        self.installation = catalog.installation
        self.groups = catalog.groups
        self.analyzer = analyzer
        self.index = index or indexing.LocalIndex(catalog)
        self.pipeline = indexing.identifier(indexing.PIPELINE, type(self.index).__name__,
                            os.getenv('FDE_ANALYSIS_DEPLOYMENT'), os.getenv('FDE_EMBEDDING_DEPLOYMENT'),
                            getattr(self.index, 'embedding', None), getattr(self.index, 'dimensions', None))
        self.slots = asyncio.Semaphore(2)
        self.queries = asyncio.Semaphore(3)
        self.tasks = set()

    def scope(self, row):
        if (row['installation'] != self.installation or row['provider'] != 'folder' or row['scope'] != UPLOAD
                or not complete(row) or not (row['approved_scope'] or '').startswith(UPLOAD + ':')):
            raise unavailable()
        if row['audience'] == 'personal':
            acl = 'user:' + row['owner']
        else:
            group = self.groups.get(row['group_id'])
            if not group or row['approved_by'] in (None, row['owner']):
                raise unavailable()
            acl = 'group:' + group
        version = int(row['approved_scope'].split(':')[1])
        if self.catalog.folder_grant(row, version) != row['approved_scope']:
            raise unavailable()
        return Scope(self.installation, row['id'], version, acl, self.pipeline)

    def recover(self):
        with self.catalog.transaction(write=True) as database:
            database.execute("""UPDATE sources SET status='Processing failed', revision=revision+1 WHERE installation=?
                AND scope=? AND status IN ('Analyzing','Indexing','Verifying')""", (self.installation, UPLOAD))
            for row in database.execute("SELECT * FROM sources WHERE installation=? AND scope=? AND status='Ready'",
                                        (self.installation, UPLOAD)).fetchall():
                try:
                    scope = self.scope(row)
                    if database.execute('SELECT 1 FROM chunks WHERE installation=? AND source_id=? AND scope=?',
                                        (self.installation, scope.source, scope.name)).fetchone():
                        continue
                except HTTPException:
                    pass
                database.execute("UPDATE sources SET status='Paused', revision=revision+1 WHERE installation=? AND id=?",
                                 (self.installation, row['id']))
                database.execute('DELETE FROM analyses WHERE installation=? AND source_id=?', (self.installation, row['id']))

    def start(self, source_id, command):
        if not command.reviewed:
            raise HTTPException(422, 'Confirm the processing and audience before publishing.')
        with self.catalog.transaction(write=True) as database:
            row = self.catalog.source(database, source_id, command.revision)
            if row['status'] not in ('Scan complete', 'Processing failed'):
                raise HTTPException(409, 'Only fully cleared folders can be published.')
            scope = self.scope(row)
            files = self.catalog.manifest(database, row)
            if folder_status(files) != 'Scan complete' or any(item['version'] != scope.version for item in files):
                raise HTTPException(409, 'Folder clearance changed.')
            database.execute("""UPDATE sources SET status='Analyzing', revision=revision+1, last_success=NULL
                WHERE installation=? AND id=?""", (self.installation, source_id))
            view = self.catalog.view(database, self.catalog.source(database, source_id))
        task = asyncio.create_task(self.process(scope, view['revision']), context=Context())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return view

    def authorized(self, database, user, source_id, revision=None):
        if (user.expires <= time() or EnterpriseEntra.USER not in user.roles
                or not user.owner.startswith(self.installation + ':')):
            raise unavailable()
        row = database.execute("""SELECT * FROM sources WHERE installation=? AND id=? AND scope=?
            AND status='Ready' AND last_success IS NOT NULL""", (self.installation, source_id, UPLOAD)).fetchone()
        if not row or revision is not None and revision != row['revision']:
            raise unavailable()
        scope = self.scope(row)
        if row['audience'] == 'personal':
            if row['owner'] != user.owner or not self.catalog.policy(database).personal_sources:
                raise unavailable()
        elif self.groups[row['group_id']] not in user.groups:
            raise unavailable()
        files = self.catalog.manifest(database, row)
        if not files or any(item['state'] != 'Cleared' or item['version'] != scope.version for item in files):
            raise unavailable()
        count = database.execute('''SELECT count(DISTINCT position) FROM chunks
            WHERE installation=? AND source_id=? AND scope=? AND acl=?''',
            (self.installation, source_id, scope.name, scope.acl)).fetchone()[0]
        if count != len(files):
            raise unavailable()
        return row, scope

    def choices(self, user, *, selection=None):
        sources = []
        with self.catalog.transaction() as database:
            for item in database.execute("SELECT id FROM sources WHERE installation=? AND scope=? AND status='Ready'",
                                         (self.installation, UPLOAD)):
                if selection is not None and item['id'] not in selection:
                    continue
                try:
                    revision = selection[item['id']] if selection is not None else None
                    row, scope = self.authorized(database, user, item['id'], revision)
                except HTTPException:
                    continue
                tables = []
                files = database.execute('''SELECT position, path, json_extract(evidence,'$.tables') AS tables
                    FROM analyses JOIN library_files USING (installation, source_id, position)
                    WHERE installation=? AND source_id=? AND scope=?''', (self.installation, scope.source, scope.name))
                for file in files:
                    for table in json.loads(file['tables']):
                        columns = [cell['value'] for cell in table['rows'][0]['cells']]
                        tables.append(dict(position=file['position'], path=file['path'], sheet=table['sheet'],
                                           warnings=table['warnings'], columns=columns))
                sources.append(dict(id=scope.source, name=row['name'], revision=row['revision'], version=scope.version,
                                    updated=row['last_success'], audience=row['audience'], tables=tables))
        return sources

    def preview(self, user, source_id, revision):
        with self.catalog.transaction() as database:
            _, scope = self.authorized(database, user, source_id, revision)
            first = database.execute('''SELECT id FROM chunks WHERE installation=? AND source_id=? AND scope=? AND acl=?
                ORDER BY number LIMIT 1''', (self.installation, source_id, scope.name, scope.acl)).fetchone()
            if not first:
                raise unavailable()
            return self.evidence(database, user, source_id, revision, first['id'])

    def original(self, user, source_id, revision, position):
        with self.catalog.transaction() as database:
            _, scope = self.authorized(database, user, source_id, revision)
            entry = database.execute('''SELECT path, digest, original FROM library_files
                WHERE installation=? AND source_id=? AND version=? AND position=? AND state='Cleared' ''',
                (self.installation, source_id, scope.version, position)).fetchone()
            if not entry or not entry['original'] or hashlib.sha256(entry['original']).hexdigest() != entry['digest']:
                raise unavailable()
            return entry['path'], entry['original']

    def evidence(self, database, user, source_id, revision, chunk_id):
        row, scope = self.authorized(database, user, source_id, revision)
        hit = database.execute('''SELECT chunks.record, library_files.path, library_files.digest, chunks.position,
            json_extract(analyses.evidence,'$.analyzer') AS analyzer, json_extract(analyses.evidence,'$.api_version') AS api_version
            FROM chunks JOIN library_files USING (installation, source_id, position)
            JOIN analyses USING (installation, source_id, position)
            WHERE chunks.installation=? AND chunks.source_id=? AND chunks.scope=? AND chunks.acl=? AND chunks.id=?
            AND analyses.scope=chunks.scope AND analyses.digest=library_files.digest AND library_files.version=?
            AND library_files.state='Cleared' ''', (self.installation, source_id, scope.name, scope.acl, chunk_id, scope.version)).fetchone()
        if not hit:
            raise unavailable()
        record = json.loads(hit['record'])
        if (record['scope'], record['source'], record['version'], record['acl'], record['digest'], record['position'], record['id']) != (
                scope.name, source_id, scope.version, scope.acl, hit['digest'], hit['position'], chunk_id):
            raise unavailable()
        return dict(source=source_id, name=row['name'], position=hit['position'], revision=revision, version=scope.version,
                    path=hit['path'], location=record['location'], updated=row['last_success'], kind=record['kind'],
                    generated=record['generated'], text=record['content'], analyzer=hit['analyzer'], api_version=hit['api_version'])

    def total(self, database, user, source_id, revision, calculation):
        row, scope = self.authorized(database, user, source_id, revision)
        entry = database.execute('''SELECT evidence, path FROM analyses JOIN library_files USING (installation, source_id, position)
            WHERE installation=? AND source_id=? AND scope=? AND position=? AND version=?
            AND analyses.digest=library_files.digest AND state='Cleared' ''',
            (self.installation, source_id, scope.name, calculation.position, scope.version)).fetchone()
        if not entry:
            raise unavailable()
        tables = json.loads(entry['evidence'])['tables']
        table = next((table for table in tables if table['sheet'] == calculation.sheet), None)
        if not table:
            raise unavailable()
        result = column_total(table, calculation.column, match=calculation.match)
        return dict(source=source_id, name=row['name'], position=calculation.position, revision=revision,
                    version=scope.version, path=entry['path'], updated=row['last_success'], kind='total', generated=False,
                    location=f"{result['sheet']}!{result['cells'][0]} ({result['count']} matching rows)",
                    cells=result['cells'], text=f"Total {result['column']}: {result['value']}")

    def resolve(self, user, selection):
        with self.catalog.transaction() as database:
            return {source: self.authorized(database, user, source, revision)[1] for source, revision in selection.items()}

    async def search_knowledge(self, user, selection, question, calculation=None):
        """Read only explicitly selected, still-authorized versions; never trust text returned by a search service."""
        if not selection:
            raise HTTPException(422, 'Choose at least one library.')
        scopes = self.resolve(user, selection)

        async def query(source, scope):
            async with self.queries:
                self.resolve(user, {source: selection[source]})
                try:
                    async with asyncio.timeout(30):
                        return await self.index.retrieve(scope, question, acl=scope.acl, source=source)
                except Exception:
                    return None

        batches = await asyncio.gather(*(query(source, scope) for source, scope in scopes.items()))
        searched, failed, citations = [], [], []
        with self.catalog.transaction() as database:
            for (source, revision), batch in zip(selection.items(), batches):
                self.authorized(database, user, source, revision)
                if batch is None:
                    failed.append(dict(id=source, reason='search_failed'))
                    continue
                searched.append(source)
                if calculation is not None and calculation.source == source:
                    try:
                        citations.append(self.total(database, user, source, revision, calculation))
                    except IngestionError:
                        failed.append(dict(id=source, reason='incomplete_total'))
                    continue
                for key in batch[:5]:
                    citations.append(self.evidence(database, user, source, revision, key))
        return dict(searched=searched, failed=failed, citations=citations)

    def active(self, database, scope, revision):
        row = database.execute('SELECT * FROM sources WHERE installation=? AND id=?',
                               (self.installation, scope.source)).fetchone()
        if (not row or row['revision'] != revision or row['status'] not in PROCESSING or self.scope(row) != scope
                or row['audience'] == 'personal' and not self.catalog.policy(database).personal_sources):
            raise unavailable()
        return row

    def stage(self, scope, revision, state, *, reason=None, position=None):
        with self.catalog.transaction(write=True) as database:
            self.active(database, scope, revision)
            if reason:
                database.execute('UPDATE library_files SET reason=? WHERE installation=? AND source_id=? AND position=?',
                                 (reason, self.installation, scope.source, position))
            database.execute('''UPDATE sources SET status=?, last_success=?, revision=revision+?
                WHERE installation=? AND id=?''', (state, now() if state == 'Ready' else None, int(state not in PROCESSING),
                                                  self.installation, scope.source))

    def load(self, scope, revision):
        with self.catalog.transaction() as database:
            self.active(database, scope, revision)
            return database.execute('''SELECT * FROM library_files WHERE installation=? AND source_id=? ORDER BY position''',
                                    (self.installation, scope.source)).fetchall()

    async def analyze(self, scope, revision, entry):
        keys = (self.installation, scope.source, entry['position'])
        with self.catalog.transaction() as database:
            self.active(database, scope, revision)
            cached = database.execute('''SELECT evidence FROM analyses WHERE installation=? AND source_id=? AND position=?
                AND scope=? AND digest=?''', (*keys, scope.name, entry['digest'])).fetchone()
        if cached:
            await indexing.validate_copy(scope, entry)
            evidence = json.loads(cached['evidence'])
        else:
            evidence = await indexing.extract(self.analyzer, scope, entry)
        documents = await asyncio.to_thread(indexing.documents, scope, entry, evidence)
        if hasattr(self.index, 'vectorize'):
            for item in documents:
                if item['id'] in evidence.get('vectors', {}):
                    item['vector'] = evidence['vectors'][item['id']]
            await self.index.vectorize(documents)
            evidence['vectors'] = {item['id']: item['vector'] for item in documents}
        with self.catalog.transaction(write=True) as database:
            self.active(database, scope, revision)
            database.execute('INSERT OR REPLACE INTO analyses VALUES (?,?,?,?,?,?)',
                             (*keys, scope.name, entry['digest'], json.dumps(evidence, allow_nan=False)))
        return documents

    def store(self, scope, revision, records):
        with self.catalog.transaction(write=True) as database:
            self.active(database, scope, revision)
            database.execute('DELETE FROM chunks WHERE installation=? AND source_id=?', (self.installation, scope.source))
            for record in records:
                cursor = database.execute('''INSERT INTO chunks (id,installation,source_id,position,scope,acl,record)
                    VALUES (?,?,?,?,?,?,?)''', (record['id'], self.installation, scope.source, record['position'],
                                                scope.name, scope.acl, json.dumps({key: value for key, value in record.items()
                                                                                  if key != 'vector'})))
                database.execute('INSERT INTO library_text(rowid,content) VALUES (?,?)', (cursor.lastrowid, record['content']))
            database.execute('UPDATE library_files SET reason=NULL WHERE installation=? AND source_id=?',
                             (self.installation, scope.source))

    async def verify(self, scope, records, *, authorize=None):
        for probe in records:
            question = ' '.join(indexing.terms(probe['content'])[:8])
            if question:
                break
        else:
            raise IngestionError('probe_no_terms')
        options = dict(authorize=authorize, probe_id=probe['id']) if authorize is not None else {}

        async def check(name, acl, source):
            if authorize is not None:
                logging.getLogger('fde.publication').info('publication stage=retrieval probe=%s status=started', name)
            return await self.index.retrieve(scope, question, acl=acl, source=source, **options)

        hits = await check('known_passage', scope.acl, scope.source)
        if probe['id'] not in hits or not set(hits) <= {record['id'] for record in records}:
            raise IngestionError('probe_passage_missing')
        if await check('wrong_source', scope.acl, 'outside') != []:
            raise IngestionError('probe_source_failed')
        if await check('denied_audience', 'denied', scope.source) != []:
            raise IngestionError('probe_audience_failed')

    async def process(self, scope, revision):
        position = 0
        try:
            async with self.slots:
                records = []
                for entry in await asyncio.to_thread(self.load, scope, revision):
                    position = entry['position']
                    records.extend(await self.analyze(scope, revision, entry))
                    if len(records) > indexing.MAX_CHUNKS:
                        raise IngestionError('index_capacity')
                if not records:
                    raise IngestionError('empty_analysis')
                self.stage(scope, revision, 'Indexing')
                await asyncio.to_thread(self.store, scope, revision, records)
                if await self.index.publish(scope, records) != len(records):
                    raise IngestionError('partial_index')
                self.stage(scope, revision, 'Verifying')
                await self.verify(scope, records)
                self.stage(scope, revision, 'Ready')
        except (Exception, asyncio.CancelledError) as error:
            reason = str(error) if isinstance(error, IngestionError) and re.fullmatch('[a-z_]{1,48}', str(error)) else 'processing_failed'
            try:
                self.stage(scope, revision, 'Processing failed', reason=reason, position=position)
            except HTTPException:
                pass

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if hasattr(self.index, 'close'):
            await self.index.close()