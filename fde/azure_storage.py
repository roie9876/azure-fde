"""Entra-only storage for the bounded, single-installation enterprise workspace."""

import base64
import hashlib
import json
import re
from contextlib import contextmanager
from email.utils import formatdate
from time import time
from uuid import UUID, uuid4, uuid5
from xml.etree import ElementTree

import httpx
from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from defusedxml.ElementTree import fromstring
from fastapi import HTTPException

from .ingestion import IngestionError


STORAGE_SCOPE = 'https://storage.azure.com/.default'
MAX_CATALOG = 700 * 1024
BLOCK = 45 * 1024


class AzureStorage:
    def __init__(self, account, installation, credential, *, transport=None):
        if not re.fullmatch(r'[a-z0-9]{3,24}', account):
            raise ValueError('Expected an Azure storage account name.')
        self.account = account
        self.partition = hashlib.sha256(installation.encode()).hexdigest()
        self.credential = credential
        self.client = httpx.Client(transport=transport, trust_env=False, follow_redirects=False, timeout=15)
        self.row = f"FdeSources(PartitionKey='{self.partition}',RowKey='catalog')"
        self.health_row = f"FdeSources(PartitionKey='{self.partition}',RowKey='worker')"

    def request(self, service, method, route, *, headers=None, **options):
        token = self.credential.get_token(STORAGE_SCOPE)
        auth = {'Authorization': 'Bearer ' + token.token, 'x-ms-client-request-id': str(uuid4()),
                'x-ms-version': '2023-11-03', 'x-ms-date': formatdate(usegmt=True)}
        if service == 'table':
            auth.update({'Accept': 'application/json;odata=nometadata', 'DataServiceVersion': '3.0',
                         'MaxDataServiceVersion': '3.0', 'Content-Type': 'application/json'})
        return self.client.request(method, f'https://{self.account}.{service}.core.windows.net/{route}',
                                   headers={**auth, **(headers or {})}, **options)

    def report_worker(self, binding, *, ingestion, receipts, documents, photos, busy=False):
        entity = dict(PartitionKey=self.partition, RowKey='worker', Binding=binding, Checked=int(time()),
                      Ingestion=ingestion, Receipts=receipts, Documents=documents, Photos=photos, Busy=busy)
        response = self.request('table', 'PUT', self.health_row, json=entity)
        if response.status_code != 204:
            raise IngestionError('worker_report_failed')

    def worker_status(self, binding):
        unavailable = dict(online=False, ingestion=False, receipts=False, documents=False, photos=False, busy=False)
        try:
            response = self.request('table', 'GET', self.health_row)
            if response.status_code != 200:
                return unavailable
            report = response.json()
            if (not isinstance(report, dict) or report.get('PartitionKey') != self.partition or report.get('RowKey') != 'worker'
                    or report.get('Binding') != binding or type(report.get('Checked')) is not int
                    or not -15 <= time()-report['Checked'] <= 150):
                return unavailable
            return dict(online=True, ingestion=report.get('Ingestion') is True, receipts=report.get('Receipts') is True,
                        documents=report.get('Documents') is True, photos=report.get('Photos') is True, busy=report.get('Busy') is True)
        except (ValueError, httpx.HTTPError):
            return unavailable

    @contextmanager
    def transaction(self, *, write=False):
        response = self.request('table', 'GET', self.row)
        if response.status_code == 404:
            code = response.headers.get('x-ms-error-code')
            if not code and response.headers.get('content-type', '').startswith('application/json'):
                code = response.json().get('odata.error', {}).get('code')
            if code != 'ResourceNotFound':
                raise IngestionError('catalog_unavailable')
            state = dict(policy=dict(revision=0, personal_sources=False), sources={}, collections={}, retired=[])
            etag = None
        elif response.status_code == 200 and response.headers.get('etag') not in (None, '', '*'):
            entity = response.json()
            etag = response.headers['etag']
            if (entity.get('PartitionKey') != self.partition or entity.get('RowKey') != 'catalog'
                    or not 1 <= entity.get('Blocks', 0) <= 16):
                raise IngestionError('invalid_catalog')
            payload = b''.join(base64.b64decode(entity[f'Data{index}'], validate=True) for index in range(entity['Blocks']))
            if len(payload) > MAX_CATALOG or hashlib.sha256(payload).hexdigest() != entity['Digest']:
                raise IngestionError('invalid_catalog')
            state = json.loads(payload)
        else:
            raise IngestionError('catalog_unavailable')
        yield state
        if not write:
            return
        payload = json.dumps(state, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
        if len(payload) > MAX_CATALOG:
            raise HTTPException(409, 'Catalog capacity reached. Reduce the manifest or remove unused sources.')
        digest = hashlib.sha256(payload).hexdigest()
        if etag and digest == entity['Digest']:
            return
        entity = dict(PartitionKey=self.partition, RowKey='catalog', Blocks=(len(payload)+BLOCK-1)//BLOCK,
                      Digest=digest)
        for index in range(entity['Blocks']):
            field = f'Data{index}'
            entity[field+'@odata.type'] = 'Edm.Binary'
            entity[field] = base64.b64encode(payload[index*BLOCK:(index+1)*BLOCK]).decode('ascii')
        if etag:
            saved = self.request('table', 'PUT', self.row, headers={'If-Match': etag}, json=entity)
        else:
            saved = self.request('table', 'POST', 'FdeSources', headers={'Prefer': 'return-no-content'}, json=entity)
        if saved.status_code in (409, 412):
            raise HTTPException(409, 'The catalog changed. Refresh before retrying.')
        if saved.status_code not in (201, 204):
            raise IngestionError('catalog_write_failed')

    def send(self, job):
        if not re.fullmatch('[a-f0-9]{32}', job):
            raise IngestionError('invalid_ticket')
        message = ElementTree.Element('QueueMessage')
        ElementTree.SubElement(message, 'MessageText').text = job
        result = self.request('queue', 'POST', 'ingestion/messages', content=ElementTree.tostring(message),
                              headers={'Content-Type': 'application/xml'})
        if result.status_code != 201:
            raise IngestionError('queue_unavailable')

    def receive(self, queue='ingestion'):
        if queue not in ('ingestion', 'scan-results'):
            raise ValueError('Unexpected queue.')
        visibility = 30 if queue == 'scan-results' else 960
        result = self.request('queue', 'GET', queue + '/messages', params={'numofmessages': 1, 'visibilitytimeout': visibility})
        if result.status_code != 200 or len(result.content) > 128*1024:
            raise IngestionError('queue_unavailable')
        root = fromstring(result.content)
        if root.tag != 'QueueMessagesList' or len(root) > 1:
            raise IngestionError('invalid_ticket')
        if not len(root):
            return None
        message = root[0]
        return (queue, str(UUID(message.findtext('MessageId'))), message.findtext('PopReceipt'),
                message.findtext('MessageText'), int(message.findtext('DequeueCount')))

    def acknowledge(self, message):
        queue, key, receipt, _, _ = message
        result = self.request('queue', 'DELETE', f'{queue}/messages/{key}', params={'popreceipt': receipt})
        if result.status_code != 204:
            raise IngestionError('queue_receipt_lost')

    def close(self):
        self.client.close()


class Copies:
    def __init__(self, container, partition, *, kind='originals'):
        if kind not in ('originals', 'analysis'):
            raise ValueError('Unknown enterprise container.')
        self.container = container
        self.partition = partition
        self.kind = kind

    def reserve(self, state, source, version, sizes):
        transfer = dict(ticket=uuid4().hex, kind=self.kind, source=source, version=version,
                        sizes=sizes, expires=int(time())+3600)
        state.setdefault('staging', {})[transfer['ticket']] = transfer
        return transfer

    def key(self, transfer, position):
        if transfer['kind'] != self.kind:
            raise IngestionError('invalid_copy')
        name = uuid5(UUID(transfer['ticket']), str(position)).hex
        return f"{transfer['source']}/{transfer['version']}/{name}"

    def commit(self, state, transfer, refs):
        staging = state.get('staging', {})
        if (staging.get(transfer['ticket']) != transfer or transfer.get('closed') or time() >= transfer['expires']
                or [ref['size'] for ref in refs] != transfer['sizes']
                or any(ref['key'] != self.key(transfer, position) for position, ref in enumerate(refs))):
            raise HTTPException(409, 'The transfer expired or changed. Refresh the source before retrying.')
        del staging[transfer['ticket']]

    def expired(self, state):
        return next((item for item in state.get('staging', {}).values()
                     if item['kind'] == self.kind and max(item['expires'], item.get('retry', 0)) <= time()), None)

    def in_progress(self, state, key):
        for transfer in state.get('staging', {}).values():
            if (transfer['kind'] == self.kind and not transfer.get('closed') and time() < transfer['expires']
                    and key.startswith(f"{transfer['source']}/{transfer['version']}/")
                    and any(self.key(transfer, position) == key for position in range(len(transfer['sizes'])))):
                return True
        return False

    def discard(self, catalog, transfer):
        ticket = transfer['ticket']
        with catalog.transaction(write=True) as state:
            current = state.get('staging', {}).get(ticket)
            if current != transfer or current['kind'] != self.kind:
                return
            current.update(closed=True, retry=int(time())+60)
        for position, size in enumerate(current['sizes']):
            key = self.key(current, position)
            try:
                properties = self.blob(key).get_blob_properties()
            except ResourceNotFoundError as error:
                if getattr(error, 'error_code', None) != 'BlobNotFound':
                    raise
                continue
            if properties.size != size or (properties.metadata or {}).get('fde_transfer') != ticket:
                raise IngestionError('invalid_retirement')
            self.remove(dict(key=key, etag=properties.etag))
        with catalog.transaction(write=True) as state:
            if state.get('staging', {}).get(ticket) == current:
                del state['staging'][ticket]

    def blob(self, key):
        if not re.fullmatch(r'[0-9a-f]{32}/[1-9][0-9]*/[0-9a-f]{32}', key):
            raise IngestionError('invalid_copy')
        return self.container.get_blob_client(f'{self.partition}/{key}')

    def store(self, source, version, data, *, transfer, position=0):
        if (transfer['source'] != source or transfer['version'] != version or transfer['sizes'][position] != len(data)
                or transfer.get('closed') or time() >= transfer['expires']):
            raise IngestionError('invalid_copy')
        key = self.key(transfer, position)
        metadata = {'fde_transfer':transfer['ticket']}
        result = self.blob(key).upload_blob(data, overwrite=False, metadata=metadata)
        return dict(key=key, etag=result['etag'], size=len(data), digest=hashlib.sha256(data).hexdigest())

    def read(self, ref, limit):
        if not 0 < ref['size'] <= limit or ref['etag'] in ('', '*', None):
            raise IngestionError('invalid_copy')
        stream = self.blob(ref['key']).download_blob(offset=0, length=ref['size']+1, etag=ref['etag'],
                                                    match_condition=MatchConditions.IfNotModified)
        data = stream.readall()
        if len(data) != ref['size'] or hashlib.sha256(data).hexdigest() != ref['digest']:
            raise IngestionError('content_mismatch')
        return data

    def remove(self, ref):
        if ref['etag'] in ('', '*', None):
            raise IngestionError('invalid_copy')
        try:
            self.blob(ref['key']).delete_blob(etag=ref['etag'], match_condition=MatchConditions.IfNotModified)
        except ResourceNotFoundError as error:
            if getattr(error, 'error_code', None) != 'BlobNotFound':
                raise