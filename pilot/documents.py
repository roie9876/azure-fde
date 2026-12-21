"""Bounded, table-aware context from Foundry Content Understanding layout results."""

import asyncio
import base64
import io
import json
import re
from collections import defaultdict

from azure.core.exceptions import AzureError, HttpResponseError
from pypdf import PdfReader

from research.solo import ResponseFailure


ANALYZER = 'prebuilt-layout'
API_VERSION = '2025-11-01'
MAX_PAGES = 500
CONTEXT_BYTES = 96 * 1024
ROW_GROUP_BYTES = 3000


def pdf_pages(raw):
    try:
        document = PdfReader(io.BytesIO(raw))
        if document.is_encrypted or '/Collection' in document.root_object:
            raise ResponseFailure('pdf_protected')
        names = document.root_object.get('/Names')
        if names and '/EmbeddedFiles' in names.get_object():
            raise ResponseFailure('pdf_protected')
        count = len(document.pages)
        if not count:
            raise ResponseFailure('pdf_invalid')
        return count
    except ResponseFailure:
        raise
    except Exception:
        raise ResponseFailure('pdf_invalid') from None


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def page_of(item, fallback):
    source = re.search(r'D\((\d+)[,)]', item.get('source') or '')
    return int(source[1]) if source else fallback


def table_blocks(table, number, heading, preceding, page):
    width, height = table['columnCount'], table['rowCount']
    if not 1 <= width <= 512 or not 1 <= height or width * height > 1_000_000:
        raise ResponseFailure('pdf_too_large')
    by_row = defaultdict(list)
    header_rows = set()
    for cell in table['cells']:
        row, column = cell['rowIndex'], cell['columnIndex']
        across, down = cell.get('columnSpan') or 1, cell.get('rowSpan') or 1
        if not (0 <= row < row + down <= height and 0 <= column < column + across <= width):
            raise ResponseFailure('pdf_layout')
        if cell.get('kind') in ('columnHeader', 'stubHead'):
            header_rows.add(row)
        by_row[row].append(cell)
    if not by_row:
        raise ResponseFailure('pdf_layout')
    schema = dict(table=number, section=heading, context=preceding, page=page,
                  caption=(table.get('caption') or {}).get('content'), rowCount=height, columnCount=width,
                  footnotes=[note['content'] for note in table.get('footnotes') or []])
    schema = {key: value for key, value in schema.items() if value}
    headers, rows, spanning = [], [], {}
    size = 0
    for row in range(height):
        cells = [None] * width
        for column, (end, origin) in list(spanning.items()):
            if row < end:
                cells[column] = origin
            else:
                del spanning[column]
        for cell in by_row[row]:
            column = cell['columnIndex']
            across, down = cell.get('columnSpan') or 1, cell.get('rowSpan') or 1
            value = cell['content']
            if across > 1 or down > 1:
                value = dict(value=value, origin=[row + 1, column + 1], columnSpan=across, rowSpan=down)
            elif cell.get('kind') in ('rowHeader', 'description', 'stubHead'):
                value = dict(value=value, kind=cell['kind'])
            cells[column] = value
            if down > 1:
                spanning[column] = (row + down, value)
        record = dict(row=row + 1, page=page_of(by_row[row][0], page) if by_row[row] else page, cells=cells)
        if row in header_rows:
            if rows:
                yield dict(schema, headers=headers, rows=rows)
                headers, rows, size = [], [], 0
            headers.append(record)
            continue
        if not header_rows and row == 0:
            schema['unclassifiedFirstRow'] = record
        length = len(encode(record).encode())
        if rows and size + length > ROW_GROUP_BYTES:
            yield dict(schema, headers=headers, rows=rows)
            rows, size = [], 0
        rows.append(record)
        size += length
    if rows or headers:
        yield dict(schema, headers=headers, rows=rows)


def blocks(contents):
    number = 0
    for content in contents:
        markdown = content.get('markdown') or ''
        if re.search(r'(?i)this pdf (?:file is|document has been) protected', markdown):
            raise ResponseFailure('pdf_protected')
        start = content.get('startPageNumber', 1)
        tables = content.get('tables') or []
        paragraphs = content.get('paragraphs') or []
        if not tables and not paragraphs:
            if markdown.strip():
                yield dict(page=start, text=markdown)
            continue
        elements = []
        for table in tables:
            elements.append(((table.get('span') or {}).get('offset', len(markdown)), 'table', table))
        for paragraph in paragraphs:
            elements.append(((paragraph.get('span') or {}).get('offset', 0), 'paragraph', paragraph))
        headings, preceding, table_end = [], '', -1
        for offset, kind, element in sorted(elements, key=lambda item: item[0]):
            page = page_of(element, start)
            if kind == 'table':
                number += 1
                table_end = offset + (element.get('span') or {}).get('length', 0)
                yield from table_blocks(element, number, list(headings), preceding, page)
                continue
            role = element.get('role')
            text = element.get('content', '').strip()
            if offset < table_end or not text or role in ('pageHeader', 'pageFooter', 'pageNumber'):
                continue
            if role in ('title', 'sectionHeading'):
                prefix = markdown[markdown.rfind('\n', 0, offset) + 1:offset + 7]
                match = re.match(r'^(#{1,6})\s', prefix)
                level = len(match[1]) if match else (1 if role == 'title' else 2)
                headings = headings[:level - 1] + [text]
                preceding = ''
            else:
                preceding = text[-600:]
            yield dict(page=page, section=headings, text=text)


def layout_context(result, question, file_number, pages, budget):
    terms = set(re.findall(r'[\w.-]{2,}', question.casefold()))
    candidates = []
    tables, row_count = set(), 0
    for index, block in enumerate(blocks(result.contents)):
        if 'table' in block:
            tables.add(block['table'])
            row_count += len(block['rows'])
        text = encode(block)
        matches = len(terms.intersection(re.findall(r'[\w.-]{2,}', text.casefold())))
        candidates.append((matches, 'table' in block, index, text, len(block.get('rows', []))))
    if not candidates:
        raise ResponseFailure('pdf_layout')
    selected, remaining, included = [], budget - 512, 0
    for _, _, index, text, count in sorted(candidates, key=lambda item: (-item[0], -item[1], item[2])):
        size = len(text.encode()) + 1
        if size <= remaining:
            selected.append((index, text))
            remaining -= size
            included += count
    if not selected or (row_count and not included):
        raise ResponseFailure('pdf_too_large')
    summary = dict(file=file_number, pages=pages, tables=len(tables), rows=row_count, included_rows=included,
                   partial=len(selected) != len(candidates) or bool(result.warnings))
    context = encode(summary) + '\n' + '\n'.join(text for _, text in sorted(selected))
    return dict(type='input_text', text=context), summary


async def extract(client, attachments, question):
    files = list(attachments)
    documents = []
    for index, part in enumerate(files):
        if part['type'] == 'input_file':
            raw = base64.b64decode(part['file_data'].split(',', 1)[1], validate=True)
            pages = await asyncio.to_thread(pdf_pages, raw)
            documents.append((index, raw, pages))
    if sum(pages for _, _, pages in documents) > MAX_PAGES:
        raise ResponseFailure('pdf_too_large')
    summaries = []
    for index, raw, pages in documents:
        try:
            poller = await client.begin_analyze_binary(ANALYZER, raw, content_type='application/pdf')
            result = await poller.result()
            files[index], summary = await asyncio.to_thread(layout_context, result, question, index + 1,
                                                            pages, CONTEXT_BYTES // len(documents))
        except HttpResponseError as error:
            if error.status_code in (401, 403):
                raise ResponseFailure('pdf_access') from None
            if error.status_code in (400, 415, 422):
                raise ResponseFailure('pdf_invalid') from None
            raise ResponseFailure('pdf_service') from None
        except (AzureError, TimeoutError):
            raise ResponseFailure('pdf_service') from None
        except (KeyError, TypeError, ValueError):
            raise ResponseFailure('pdf_layout') from None
        summaries.append(summary)
    return files, summaries