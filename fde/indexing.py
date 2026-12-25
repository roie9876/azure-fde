"""Version-bound library evidence. Only stored, authorized chunks may become citations."""

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from . import ingestion, structured
from .ingestion import IngestionError


PIPELINE = 'folder-v1'
MAX_CHUNKS = 5000
CHUNK_SIZE = 2400


def identifier(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


@dataclass(frozen=True)
class Scope:
    installation: str
    source: str
    version: int
    acl: str
    pipeline: str = PIPELINE

    @property
    def name(self):
        return 'fde-' + identifier(self.pipeline, self.installation, self.source, self.version, self.acl)[:40]


def _span(span, markdown):
    start, length = span.get('offset'), span.get('length')
    if type(start) is not int or type(length) is not int or not 0 <= start < start + length <= len(markdown):
        raise IngestionError('incomplete_chunk')
    return start, start+length


def _page_spans(content, markdown):
    spans = []
    for page in content.get('pages') or []:
        number = page.get('pageNumber')
        if (type(number) is not int or number < 1 or number < content.get('startPageNumber', 1)
                or number > content.get('endPageNumber', number)):
            raise IngestionError('invalid_page_reference')
        for span in page.get('spans') or []:
            start, end = _span(span, markdown)
            spans.append((start, end, number))
    spans.sort()
    for previous, current in zip(spans, spans[1:]):
        if previous[1] > current[0] or previous[2] > current[2]:
            raise IngestionError('invalid_page_reference')
    return spans


def _sections(content, number):
    page = content.get('startPageNumber')
    end = content.get('endPageNumber', page)
    location = f'p. {page}' if page else f'Section {number}'
    if page and end != page:
        location = f'pp. {page}-{end}'
    markdown = content.get('markdown') or ''
    spans = _page_spans(content, markdown)

    def position(item):
        sources = {int(value) for value in re.findall(r'D\((\d+)[,)]', item.get('source') or '')}
        if item.get('span'):
            start, stop = _span(item['span'], markdown)
            sources.update(ref for left, right, ref in spans if left < stop and right > start)
        if not sources:
            return location
        first, last = min(sources), max(sources)
        if first < 1 or page and (first < page or last > end):
            raise IngestionError('invalid_page_reference')
        return f'p. {first}' if first == last else f'pp. {first}-{last}'

    chunks = content.get('chunks') or []
    if chunks:
        for index, chunk in enumerate(chunks, 1):
            text = chunk.get('markdown') or chunk.get('content') or chunk.get('text')
            if not text and 'span' in chunk:
                start, stop = _span(chunk['span'], markdown)
                text = markdown[start:stop]
            yield 'section', f'{position(chunk)}, chunk {index}', text, False, chunk.get('embedding')
    elif markdown:
        cursor = 0
        for start, stop, reference in spans:
            if markdown[cursor:start].strip():
                yield 'section', location, markdown[cursor:start], False, None
            if markdown[start:stop].strip():
                yield 'section', f'p. {reference}', markdown[start:stop], False, None
            cursor = stop
        if markdown[cursor:].strip():
            yield 'section', location, markdown[cursor:], False, None
    for index, table in enumerate(content.get('tables') or [], 1):
        lines = [f"R{cell['rowIndex']+1}C{cell['columnIndex']+1}: {cell['content']}" for cell in table.get('cells', [])]
        if lines:
            yield 'table', f'{position(table)}, table {index}', '\n'.join(lines), False, None
    for index, figure in enumerate(content.get('figures') or [], 1):
        caption = figure.get('caption') or ''
        if isinstance(caption, dict):
            caption = caption.get('content', '')
        labels = [label.get('content', '') if isinstance(label, dict) else label for label in figure.get('labels', [])]
        text = '\n'.join(filter(None, [caption, *labels]))
        name = f"{position(figure)}, figure {figure.get('id') or index}"
        if text:
            yield 'figure', name, text, False, None
        for key in ('description', 'mermaid', 'diagram'):
            if figure.get(key):
                yield 'interpretation', name, figure[key], True, None
    summary = ((content.get('fields') or {}).get('Summary') or {}).get('valueString')
    if summary:
        yield 'summary', location, summary, True, None


def _rows(table):
    rows = table['rows']
    headers = [cell['value'] for cell in rows[0]['cells']]
    for start in range(1, len(rows), 10):
        batch = rows[start:start + 10]
        text = '\n'.join(' | '.join(f"{cell['ref']} {name}: {cell['value']}" for name, cell in zip(headers, row['cells']))
                         for row in batch)
        location = f"{table['sheet']}!{batch[0]['cells'][0]['ref']}:{batch[-1]['cells'][-1]['ref']}"
        yield 'rows', location, text, False, None


def passages(evidence):
    if evidence.get('diagram_pages'):
        for page in evidence['diagram_pages']:
            location = f"Draw.io page {page['page']}" + (f": {page['name']}" if page['name'] else '')
            yield 'diagram', location, page['text'], False, None
    elif evidence.get('commit'):
        lines = evidence['text'].replace('\r\n', '\n').removesuffix('\n').split('\n')
        for start in range(0, len(lines), 30):
            text = '\n'.join(lines[start:start+30])
            line = start+1
            for offset in range(0, len(text), CHUNK_SIZE):
                part = text[offset:offset+CHUNK_SIZE]
                visible = part.strip('\n')
                if visible.strip():
                    first = line + part.index(visible)
                    last = first + visible.count('\n')
                    location = f"{evidence['commit']} L{first}-L{last} (declared, not deployed)"
                    if evidence.get('redacted'):
                        location += ' (filtered copy)'
                    yield 'declaration', location, part, False, None
                line += part.count('\n')
    elif evidence['tables']:
        for table in evidence['tables']:
            yield from _rows(table)
    else:
        for number, content in enumerate(evidence['contents'], 1):
            yield from _sections(content, number)


def documents(scope, entry, evidence):
    output = []
    for kind, location, text, generated, vector in passages(evidence):
        if evidence.get('revision_commit'):
            location = f"{evidence['revision_commit']} {location} (declared, not deployed)"
        if not isinstance(text, str) or not text.strip():
            raise IngestionError('incomplete_chunk')
        for start in range(0, len(text), CHUNK_SIZE):
            part = text[start:start + CHUNK_SIZE]
            if not part.strip():
                continue
            key = identifier(scope.name, entry['position'], entry['digest'], len(output), part)
            output.append(dict(id=key, scope=scope.name, source=scope.source, version=scope.version, acl=scope.acl,
                               position=entry['position'], digest=entry['digest'], location=location, kind=kind,
                               generated=generated or entry['image_kind'] == 'photo', content=part))
            if vector is not None and len(text) <= CHUNK_SIZE:
                output[-1]['vector'] = vector
            if len(output) > MAX_CHUNKS:
                raise IngestionError('index_capacity')
    if not output:
        raise IngestionError('empty_analysis')
    return output


async def validate_copy(scope, entry, *, scan_required=True):
    data = entry['original']
    if not ingestion.eligible_state(entry, scope.version, scan_required=scan_required) or not data:
        raise IngestionError('clearance_required')
    if len(data) != entry['size'] or (await asyncio.to_thread(hashlib.sha256, data)).hexdigest() != entry['digest']:
        raise IngestionError('content_mismatch')


async def extract(analyzer, scope, entry, *, scan_required=True):
    suffix = PurePosixPath(entry['path']).suffix.lower()
    data = entry['original']
    if suffix == '.csv':
        await validate_copy(scope, entry, scan_required=scan_required)
        table = await asyncio.to_thread(structured.csv_table, data)
        return dict(analyzer='local-csv', api_version=PIPELINE, contents=[], tables=[table])
    if analyzer is None:
        raise IngestionError('analyzer_unavailable')
    result = await ingestion.analyze_cleared(analyzer, entry, tenant=scope.installation.split(':')[0],
                                             version=scope.version, scan_required=scan_required)
    tables = await asyncio.to_thread(structured.workbook_tables, data) if suffix == '.xlsx' else []
    return dict(analyzer=result.analyzer, api_version=result.api_version, contents=result.contents, tables=tables)


def terms(text):
    words = re.findall(r'[^\W_]+', text.casefold())
    return list(dict.fromkeys(word for word in words if len(word) > 1))[:32]


class LocalIndex:
    """Offline extractive search; never used as a fallback for an Azure failure."""

    def __init__(self, catalog):
        self.catalog = catalog

    async def publish(self, scope, records):
        return len(records)

    async def retrieve(self, scope, question, *, acl, source):
        words = terms(question)
        if not words:
            return []
        expression = ' OR '.join(f'"{word}"' for word in words)

        def lookup():
            with self.catalog.transaction() as database:
                hits = database.execute('''SELECT chunks.id FROM library_text
                    JOIN chunks ON chunks.rowid=library_text.rowid WHERE library_text MATCH ?
                    AND chunks.installation=? AND chunks.scope=? AND chunks.acl=? AND chunks.source_id=?
                    ORDER BY rank LIMIT 5''', (expression, scope.installation, scope.name, acl, source))
                return [hit['id'] for hit in hits]

        return await asyncio.to_thread(lookup)