"""Bounded, non-executing workbook and CSV evidence for cleared originals."""

import csv
import io
import re
from datetime import date, time, timedelta
from decimal import Decimal, localcontext
from zipfile import ZipFile

from defusedxml.ElementTree import iterparse
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, range_boundaries

from .ingestion import IngestionError


MAX_CELLS = 50_000
MAX_COLUMNS = 128
MAX_ROWS = 10_001
NUMBER = re.compile(r'[+-]?(?:0|[1-9][0-9]{0,27})(?:\.[0-9]{1,16})?')


def cell_value(value, coordinate, *, cached=False, error=False):
    if error:
        kind = 'error'
    elif value is None or value == '':
        kind = 'empty'
    elif isinstance(value, bool):
        kind = 'boolean'
    elif isinstance(value, (date, time, timedelta)):
        kind = 'date'
    elif NUMBER.fullmatch(str(value)):
        kind = 'number'
    else:
        kind = 'text'
    return dict(ref=coordinate, kind=kind, value='' if value is None else str(value), cached=cached)


def csv_table(data):
    rows = []
    try:
        reader = csv.reader(io.StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
        for number, values in enumerate(reader, 1):
            if number > MAX_ROWS or len(values) > MAX_COLUMNS or number * len(values) > MAX_CELLS:
                raise IngestionError('table_too_large')
            if not values or not any(value.strip() for value in values):
                continue
            if rows and len(values) != len(rows[0]['cells']):
                raise IngestionError('uneven_csv')
            cells = [cell_value(value, f'{get_column_letter(column)}{number}') for column, value in enumerate(values, 1)]
            rows.append(dict(number=number, cells=cells))
    except (UnicodeError, csv.Error):
        raise IngestionError('invalid_csv') from None
    if len(rows) < 2:
        raise IngestionError('empty_table')
    return dict(sheet='CSV', rows=rows, warnings=[])


def _check_workbook(data):
    with ZipFile(io.BytesIO(data)) as archive:
        if sum(item.file_size for item in archive.infolist()) > 64 * 1024 * 1024:
            raise IngestionError('table_too_large')
        cells = 0
        for name in archive.namelist():
            if not name.startswith('xl/worksheets/') or not name.endswith('.xml'):
                continue
            with archive.open(name) as stream:
                for _, item in iterparse(stream):
                    tag = item.tag.rsplit('}', 1)[-1]
                    if tag in ('c', 'mergeCell'):
                        first, top, last, bottom = range_boundaries(item.get('r' if tag == 'c' else 'ref'))
                        cells += (last - first + 1) * (bottom - top + 1)
                        if last > MAX_COLUMNS or bottom > MAX_ROWS or cells > MAX_CELLS:
                            raise IngestionError('table_too_large')
                    item.clear()


def workbook_tables(data):
    try:
        _check_workbook(data)
        workbook = load_workbook(io.BytesIO(data), keep_links=False)
        values = load_workbook(io.BytesIO(data), data_only=True, keep_links=False)
        hidden = any(sheet.sheet_state != 'visible' for sheet in workbook.worksheets)
        tables = []
        remaining = MAX_CELLS
        for sheet in workbook.worksheets:
            if sheet.sheet_state != 'visible':
                continue
            remaining -= sheet.max_row * sheet.max_column
            if remaining < 0 or sheet.max_row > MAX_ROWS or sheet.max_column > MAX_COLUMNS:
                raise IngestionError('table_too_large')
            warnings = {'hidden_sheet'} if hidden else set()
            if sheet.merged_cells.ranges:
                warnings.add('merged_cells')
            excluded = {column for dim in sheet.column_dimensions.values() if dim.hidden
                        for column in range(dim.min, min(dim.max, sheet.max_column) + 1)}
            if excluded:
                warnings.add('hidden_column')
            rows = []
            for number, row in enumerate(sheet.iter_rows(), 1):
                if sheet.row_dimensions[number].hidden:
                    warnings.add('hidden_row')
                    continue
                cells = []
                for column, cell in enumerate(row, 1):
                    if column in excluded:
                        continue
                    formula = cell.data_type == 'f'
                    actual = values[sheet.title][cell.coordinate] if formula else cell
                    if formula:
                        warnings.add('missing_formula_result' if actual.value is None else 'cached_formula')
                    if actual.data_type == 'e':
                        warnings.add('cell_error')
                    cells.append(cell_value(actual.value, cell.coordinate, cached=formula, error=actual.data_type == 'e'))
                if any(item['value'] for item in cells):
                    rows.append(dict(number=number, cells=cells))
            if rows:
                tables.append(dict(sheet=sheet.title, rows=rows, warnings=sorted(warnings)))
        if not tables:
            raise IngestionError('empty_table')
        return tables
    except IngestionError:
        raise
    except Exception:
        raise IngestionError('invalid_workbook') from None


def column_total(table, column, *, match=None):
    headers = [cell['value'].strip().casefold() for cell in table['rows'][0]['cells']]
    fields = [column, *(match or {})]
    if any(not field.strip() or headers.count(field.strip().casefold()) != 1 for field in fields):
        raise IngestionError('ambiguous_column')
    target = headers.index(column.strip().casefold())
    filters = [(headers.index(key.strip().casefold()), value) for key, value in (match or {}).items()]
    cells = [row['cells'][target] for row in table['rows'][1:]
             if all(row['cells'][index]['value'] == value for index, value in filters)]
    if not cells or table['warnings'] or any(cell['kind'] != 'number' for cell in cells):
        raise IngestionError('incomplete_total')
    with localcontext() as context:
        context.prec = 64
        total = sum(Decimal(cell['value']) for cell in cells)
    return dict(sheet=table['sheet'], column=column, value=format(total, 'f'), count=len(cells),
                cells=[cell['ref'] for cell in cells])