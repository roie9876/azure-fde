"""Private, short-lived Blob-backed records for the single-worker web gateway."""

import hashlib
import json
import re
import secrets
import threading
from time import time
from uuid import UUID

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import ContainerClient

from pilot.jobs import Conflict, Full
from pilot.runner import JOB_SECONDS, STANDARD_SECONDS


class BlobJobs:
    def __init__(self, account, credential, *, reserve=None, clock=time):
        if not re.fullmatch('[a-z0-9]{3,24}', account):
            raise ValueError('Invalid job storage account.')
        self.container = ContainerClient(f'https://{account}.blob.core.windows.net', 'jobs', credential=credential,
                                         retry_total=2, connection_timeout=8, read_timeout=30)
        self.reserve, self.clock = reserve, clock
        self.lock = threading.RLock()

    def close(self):
        self.container.close()

    def _get(self, job):
        try:
            stream = self.container.download_blob('state/' + job)
            state = json.loads(stream.readall())
            if state['expires'] > self.clock():
                return state, stream.properties.etag
        except ResourceNotFoundError:
            pass
        return None, None

    def _save(self, state, etag=None):
        metadata = dict(status=state['status'], expires=str(state['expires']), created=str(state['created']))
        options = dict(overwrite=True, etag=etag, match_condition=MatchConditions.IfNotModified) if etag else {}
        self.container.upload_blob('state/' + state['id'], json.dumps(state, separators=(',', ':')).encode(),
                                   metadata=metadata, **options)

    def _delete(self, name, **options):
        try:
            self.container.delete_blob(name, **options)
        except ResourceNotFoundError:
            pass

    def _active(self):
        now = self.clock()
        active = []
        for blob in self.container.list_blobs(name_starts_with='state/', include=['metadata']):
            metadata = blob.metadata
            job = blob.name.split('/')[-1]
            if float(metadata['expires']) <= now:
                try:
                    self._delete(blob.name, etag=blob.etag, match_condition=MatchConditions.IfNotModified)
                except ResourceModifiedError:
                    continue
            elif metadata['status'] in ('queued', 'running', 'paused'):
                active.append((float(metadata['created']), job, metadata['status']))
        return sorted(active)

    def submit(self, owner, request, payload):
        raw = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
        digest = hashlib.sha256(raw).hexdigest()
        job = UUID(bytes=hashlib.sha256(f'{owner}:{request}'.encode()).digest()[:16], version=4).hex
        with self.lock:
            active = self._active()
            existing, _ = self._get(job)
            if existing:
                if existing['owner'] != owner or existing['digest'] != digest:
                    raise Conflict
                return job
            if len(active) >= 10:
                raise Full
            if self.reserve:
                self.reserve()
            created = self.clock()
            source = 'input/' + secrets.token_hex(24)
            self.container.upload_blob(source, raw, metadata={'expires': str(created + 3600)})
            state = dict(id=job, owner=owner, digest=digest, status='queued', source=source, created=created,
                         expires=created + 1800, events=[], resumed=False)
            try:
                self._save(state)
            except ResourceExistsError:
                self._delete(source)
                raise Conflict from None
            return job

    def read(self, owner, job):
        state, _ = self._get(job)
        if state and state['owner'] == owner:
            return {key: state[key] for key in ('id', 'status', 'events')}

    def claim(self):
        with self.lock:
            active = self._active()
            for blob in self.container.list_blobs(name_starts_with='input/', include=['metadata']):
                if float(blob.metadata['expires']) <= self.clock():
                    self._delete(blob.name)
            for _, job, status in active:
                if status == 'running':
                    state, _ = self._get(job)
                    if state and self.clock() >= state['until']:
                        self.interrupt(job)
                    else:
                        return None
            for _, job, status in active:
                if status != 'queued':
                    continue
                state, etag = self._get(job)
                if not state or state['status'] != 'queued':
                    continue
                until = min(self.clock() + STANDARD_SECONDS + 60, state['created'] + 3600)
                state.update(status='running', until=until, expires=max(state['expires'], until), ticket=secrets.token_hex(32))
                try:
                    self._save(state, etag)
                except ResourceModifiedError:
                    return None
                return job, dict(job=job, ticket=state['ticket']), None

    def load(self, job, ticket):
        if not isinstance(job, str) or not re.fullmatch('[a-f0-9]{32}', job) or not isinstance(ticket, str):
            raise ValueError('Invalid job.')
        state, _ = self._get(job)
        if (not state or state['status'] != 'running' or self.clock() >= state['until']
                or not secrets.compare_digest(state['ticket'], ticket)):
            raise ValueError('Inactive job.')
        raw = self.container.download_blob(state['source']).readall()
        if hashlib.sha256(raw).hexdigest() != state['digest']:
            raise ValueError('Invalid input.')
        return json.loads(raw), state.get('checkpoint') if state['resumed'] else None

    def running(self, job):
        state, _ = self._get(job)
        return bool(state and state['status'] == 'running')

    def _update(self, job, action, *, owner=None, event=None, evidence=None):
        with self.lock:
            for attempt in range(3):
                state, etag = self._get(job)
                if not state or (owner and owner != state['owner']):
                    return False
                status = state['status']
                if action == 'cancel' and status in ('queued', 'running', 'paused'):
                    state.update(status='cancelled', events=[])
                elif action == 'resume' and status == 'paused':
                    state.update(status='queued', resumed=True, events=[])
                elif action in ('resume', 'cancel'):
                    return False
                elif status != 'running':
                    return False
                elif action == 'interrupt' and state.get('checkpoint') and not state['resumed']:
                    state.update(status='paused')
                elif action == 'checkpoint' and not state['resumed']:
                    state.update(checkpoint=evidence)
                elif action in ('record', 'interrupt'):
                    if event['type'] == 'progress' and event.get('step') == 'design':
                        state['until'] = min(state['until'] + JOB_SECONDS - STANDARD_SECONDS, state['created'] + 3600)
                    state['events'].append(event)
                    state['status'] = {'progress': 'running', 'error': 'failed', 'result': 'succeeded'}[event['type']]
                else:
                    return False
                cleanup = None
                if state['status'] != 'running':
                    state.pop('ticket', None)
                if state['status'] in ('failed', 'succeeded', 'cancelled'):
                    cleanup = state.pop('source')
                    state.pop('checkpoint', None)
                state['expires'] = min(self.clock() + 1800, state['created'] + 3600)
                try:
                    self._save(state, etag)
                except ResourceModifiedError:
                    if attempt == 2:
                        raise
                    continue
                if cleanup:
                    self._delete(cleanup)
                return True

    def record(self, job, event):
        return self._update(job, 'record', event=event)

    def checkpoint(self, job, evidence):
        return self._update(job, 'checkpoint', evidence=evidence)

    def interrupt(self, job=None, failure=None):
        if job:
            self._update(job, 'interrupt', event=failure or dict(type='error', code='interrupted',
                                                                message='Hosted execution was interrupted.'))

    def cancel(self, owner, job):
        self._update(job, 'cancel', owner=owner)
        return self.read(owner, job)

    def resume(self, owner, job):
        self._update(job, 'resume', owner=owner)
        return self.read(owner, job)