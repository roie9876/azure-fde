"""Saved chats: one table only the website can read, emptied on request or after the retention period."""

import base64
import json
import re
import zlib
from threading import Lock
from time import time
from uuid import UUID, uuid4

import httpx

from .ingestion import IngestionError


TABLE = 'FdeChats'
NOTICE = 'chat-history-v1'
REVIEWS = 'reviews'
BLOCK = 60 * 1024
MAX_PACKED = 900 * 1024
MAX_RECORD = 16 * 1024 * 1024
HEADER_FIELDS = ('PartitionKey', 'RowKey', 'Title', 'Name', 'Saved', 'Created', 'Sources', 'Deleted')


def row_key(value):
    if not re.fullmatch('[a-z0-9_-]{1,120}', value):
        raise IngestionError('invalid_chat')
    return value


class TableRows:
    def __init__(self, store, table=TABLE):
        self.store, self.table = store, table

    def request(self, method, route, **options):
        try:
            return self.store.request('table', method, route, **options)
        except httpx.HTTPError:
            raise IngestionError('history_unavailable') from None

    def route(self, partition, row):
        return f"{self.table}(PartitionKey='{row_key(partition)}',RowKey='{row_key(row)}')"

    def put(self, partition, row, fields):
        entity = dict(PartitionKey=partition, RowKey=row, **fields)
        if self.request('PUT', self.route(partition, row), json=entity).status_code != 204:
            raise IngestionError('history_unavailable')

    def update(self, partition, row, fields):
        response = self.request('MERGE', self.route(partition, row), headers={'If-Match': '*'}, json=fields)
        if response.status_code == 404:
            return False
        if response.status_code != 204:
            raise IngestionError('history_unavailable')
        return True

    def get(self, partition, row):
        response = self.request('GET', self.route(partition, row))
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise IngestionError('history_unavailable')
        return response.json()

    def delete(self, partition, row):
        response = self.request('DELETE', self.route(partition, row), headers={'If-Match': '*'})
        if response.status_code not in (204, 404):
            raise IngestionError('history_unavailable')

    def query(self, condition, *, select=None):
        params = {'$filter': condition}
        if select:
            params['$select'] = ','.join(select)
        while True:
            response = self.request('GET', self.table + '()', params=params)
            if response.status_code != 200:
                raise IngestionError('history_unavailable')
            yield from response.json()['value']
            following = {name: response.headers[header] for name, header in (
                ('NextPartitionKey', 'x-ms-continuation-NextPartitionKey'),
                ('NextRowKey', 'x-ms-continuation-NextRowKey')) if header in response.headers}
            if not following:
                return
            params = {**params, **following}


class LocalRows:
    """Same behavior in memory, for the offline preview and tests."""

    def __init__(self):
        self.rows = {}
        self.lock = Lock()

    def put(self, partition, row, fields):
        with self.lock:
            self.rows[row_key(partition), row_key(row)] = dict(fields)

    def update(self, partition, row, fields):
        with self.lock:
            if (partition, row) not in self.rows:
                return False
            self.rows[partition, row].update(fields)
            return True

    def get(self, partition, row):
        with self.lock:
            fields = self.rows.get((partition, row))
            return dict(fields, PartitionKey=partition, RowKey=row) if fields is not None else None

    def delete(self, partition, row):
        with self.lock:
            self.rows.pop((partition, row), None)

    def query(self, condition, *, select=None):
        operators = {'eq': lambda left, right: left == right, 'lt': lambda left, right: left < right,
                     'ge': lambda left, right: left >= right}

        def matches(entity):
            def test(term):
                name, operator, value = term.split(' ', 2)
                value = value[1:-1] if value.startswith("'") else True if value == 'true' else int(value)
                return name in entity and operators[operator](entity[name], value)
            return any(all(test(term) for term in group.split(' and ')) for group in condition.split(' or '))

        with self.lock:
            entities = [dict(fields, PartitionKey=key[0], RowKey=key[1]) for key, fields in sorted(self.rows.items())]
        return [entity for entity in entities if matches(entity)]


def pack(record):
    data = zlib.compress(json.dumps(record, ensure_ascii=False, allow_nan=False).encode())
    if len(data) > MAX_PACKED:
        raise IngestionError('chat_too_large')
    fields = dict(Blocks=(len(data) + BLOCK - 1) // BLOCK)
    for index in range(fields['Blocks']):
        fields[f'Data{index}@odata.type'] = 'Edm.Binary'
        fields[f'Data{index}'] = base64.b64encode(data[index*BLOCK:(index+1)*BLOCK]).decode('ascii')
    return fields


def unpack(entity):
    data = b''.join(base64.b64decode(entity[f'Data{index}'], validate=True) for index in range(entity['Blocks']))
    reader = zlib.decompressobj()
    record = reader.decompress(data, MAX_RECORD)
    if not reader.eof:
        raise IngestionError('invalid_chat')
    return json.loads(record)


class History:
    def __init__(self, rows, installation, *, days):
        if type(days) is not int or not 1 <= days <= 3650:
            raise ValueError('Keep chats for 1 to 3650 days.')
        self.rows, self.installation, self.days = rows, installation, days

    def partition(self, owner):
        installation, _, person = owner.rpartition(':')
        if installation != self.installation:
            raise IngestionError('invalid_chat')
        return str(UUID(person))

    def cutoff(self):
        return int(time()) - self.days * 86400

    def current(self, header):
        return bool(header) and not header.get('Deleted') and header['Saved'] >= self.cutoff()

    def summary(self, header):
        return dict(id=header['RowKey'], user=header['PartitionKey'], name=header['Name'], title=header['Title'],
                    updated=header['Saved'], sources=json.loads(header['Sources']))

    def list(self, owner=None):
        condition = f"Kind eq 'chat' and Saved ge {self.cutoff()}"
        if owner is not None:
            condition = f"PartitionKey eq '{self.partition(owner)}' and " + condition
        chats = [self.summary(row) for row in self.rows.query(condition, select=HEADER_FIELDS) if self.current(row)]
        return sorted(chats, key=lambda item: (-item['updated'], item['id']))

    def turn_rows(self, person, chat, *, select=None):
        return self.rows.query(f"PartitionKey eq '{row_key(person)}' and RowKey ge '{row_key(chat)}_' and RowKey lt '{chat}`'",
                               select=select)

    def open(self, person, chat):
        """Return a chat's summary and its turns in order, or None."""
        header = self.rows.get(person, chat)
        if not self.current(header):
            return None
        return self.summary(header), [unpack(row) for row in self.turn_rows(person, chat)]

    def save(self, owner, chat, record, *, title, name, sources, first):
        """Store one finished answer. False means the chat was deleted meanwhile, so nothing is kept."""
        person, saved = self.partition(owner), int(time())
        row = f"{chat}_{int(time()*1_000_000):016d}_{record['id']}"
        self.rows.put(person, row, dict(Kind='turn', Saved=saved, **pack(record)))
        try:
            if first:
                self.rows.put(person, chat, dict(Kind='chat', Title=title, Name=name, Saved=saved, Created=saved,
                                                 Sources=json.dumps(sources, ensure_ascii=False)))
                return True
            if self.rows.update(person, chat, dict(Name=name, Saved=saved)):
                return True
        except IngestionError:
            self.rows.delete(person, row)
            raise
        self.rows.delete(person, row)
        return False

    def drop_turns(self, person, chat, *, turn=''):
        for row in list(self.turn_rows(person, chat, select=('PartitionKey', 'RowKey'))):
            if row['RowKey'].endswith(turn):
                self.rows.delete(person, row['RowKey'])

    def forget_turn(self, person, chat, turn):
        self.drop_turns(person, chat, turn='_' + turn)

    def delete(self, person, chat):
        """Hide the chat first, so an interrupted deletion is finished by the next cleanup."""
        self.rows.update(person, row_key(chat), dict(Deleted=True))
        self.drop_turns(person, chat)
        self.rows.delete(person, chat)
        # An answer that was being saved meanwhile either appears here or finds its chat gone.
        self.drop_turns(person, chat)

    def record_review(self, admin, person, chat):
        saved = int(time())
        self.rows.put(REVIEWS, f'{int(time()*1000):013d}_{uuid4().hex}', dict(
            Kind='review', Admin=self.partition(admin), User=person, Chat=chat, Saved=saved))

    def sweep(self, *, limit=200):
        """Delete expired chats and finish interrupted deletions."""
        found = {}
        for row in self.rows.query(f'Saved lt {self.cutoff()} or Deleted eq true', select=('PartitionKey', 'RowKey')):
            key = row['RowKey'] if row['PartitionKey'] == REVIEWS else row['RowKey'].partition('_')[0]
            found[row['PartitionKey'], key] = None
        removed = 0
        for person, key in found:
            if person == REVIEWS:
                self.rows.delete(person, key)
            elif self.current(self.rows.get(person, key)):
                continue
            else:
                self.delete(person, key)
            removed += 1
            if removed >= limit:
                return True
        return False
