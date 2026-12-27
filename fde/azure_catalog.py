"""Versioned Azure Table catalog. File contents never enter the catalog or a work ticket."""

import base64
import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from time import time
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import Field

from . import ingestion
from .external import ConnectorTrust, SiteLookup, check_repository_file, repository_policy
from .gateway import Input
from .identity import EnterpriseEntra, check_access, current_user, permissions, require_action
from .indexing import Scope, identifier
from .library import unavailable
from .onboarding import (GROUPS, PROVIDERS, UPLOAD, ConnectorPolicy, audiences, folder_status,
                         owner_actions, validate_manifest)
from .runtime import now, public_question


SCAN_NOTICE_SECONDS = 600
LOCATION_REQUEST_SECONDS = 24 * 3600


def scan_payload(raw, topic):
    try:
        if not raw.lstrip().startswith(('{', '[')):
            raw = base64.b64decode(raw, validate=True).decode('utf-8')
        event = json.loads(raw)
        if isinstance(event, list) and len(event) == 1:
            event = event[0]
        if (not topic or not isinstance(event, dict) or event.get('topic', '').lower() != topic.lower()
                or event.get('dataVersion') != '1.0' or event.get('eventType') != 'Microsoft.Security.MalwareScanningResult'):
            raise ingestion.IngestionError('unexpected_scan_source')
        data = event['data']
        if (not isinstance(data, dict) or not isinstance(data.get('blobUri'), str)
                or not isinstance(data.get('eTag'), str) or not data['eTag'].strip('"')):
            raise ingestion.IngestionError('unexpected_scan_source')
        return data
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ingestion.IngestionError('unexpected_scan_source') from None


def scan_verdict(data, ref, expected):
    if data['eTag'].strip('"') != ref['etag'].strip('"'):
        return 'unmatched'
    details = data.get('scanResultDetails')
    if not isinstance(details, dict):
        return 'rejected'
    digest = details.get('sha256')
    reason = details.get('notScannedReason')
    if details.get('malwareNamesFound', []) != []:
        return 'rejected'
    matches = isinstance(digest, str) and digest.lower() == ref['digest'] == expected
    if (data.get('scanResultType') in ('Not Scanned', 'Not scanned') and isinstance(reason, str)
            and reason.partition(':')[0] == 'SAM259215' and (digest is None or matches)):
        return 'delayed'
    if data.get('scanResultType') == 'No threats found' and reason in (None, '') and matches:
        return 'clean'
    return 'rejected'


class ScanCheck(Input):
    revision: int = Field(ge=0, strict=True)
    reviewed: bool = Field(strict=True)


def conflict():
    return HTTPException(409, 'Source changed or is not in the expected state.')


def personal_repository(row):
    return row['provider'] == 'github' and row['scope'] == UPLOAD and row['audience'] == 'personal' and not row['binding']


def owner_allowed(row, user, actions):
    if row['owner'] != user.owner:
        return False
    if personal_repository(row):
        return 'add_personal' in actions
    return row['audience'] in audiences(row['provider'], actions)


def retired_versions(state):
    diagnostic = state.get('scan_check', {}).get('id')
    return [item for item in state['retired'] if item['id'] != diagnostic]


def invalidate(state, key):
    for collections in state['collections'].values():
        for name in list(collections):
            if key in collections[name].get('sources', collections[name]):
                del collections[name]


def index_receipt(row):
    receipt = row.get('receipt') or {}
    counts = receipt.get('chunks')
    if (row['status'] == 'Ready' and row.get('analysis') and row.get('index') and row['last_success']
            and receipt.get('index') == row['index'] and receipt.get('version') == row['version']
            and isinstance(counts, list) and counts and len(counts) == len(row['files'])
            and all(type(count) is int and count > 0 for count in counts)):
        return receipt
    return None


def verified_copy(entry, version):
    ref = entry.get('copy') or {}
    if (entry['version'] != version or entry['digest'] != ref.get('digest') or entry['size'] != ref.get('size')
            or not ref.get('key') or not ref.get('etag')):
        return False
    if entry['state'] == 'Uploaded':
        return entry.get('integrity') == identifier('pilot-copy', ref['key'], ref['etag'], ref['digest'])
    return entry['state'] == 'Cleared' and entry.get('proof') == identifier(ref['key'], ref['etag'], ref['digest'])


def fingerprint(source, groups):
    files = [(item['path'], item['size'], item['digest'], item['image_kind']) for item in source['files']]
    return identifier(source['id'], source['owner'], source['version'], source['audience'],
                      groups.get(source['group_id']), source['scope'], source['binding'], source['refresh'], files, source.get('origin'))


class AzureCatalog:
    def __init__(self, store, originals, auth, *, groups, pipeline, connectors=None, scan_topic='', scan_mode='defender'):
        self.store, self.originals = store, originals
        self.installation = f'{auth.tenant}:{auth.audience}'
        self.groups = {key: str(UUID(value)) for key, value in groups.items()}
        if (not self.groups.keys() <= GROUPS.keys() or len(set(self.groups.values())) != len(self.groups)
                or str(UUID(int=0)) in self.groups.values()):
            raise ValueError('Expected distinct, nonempty group IDs for known audiences.')
        self.pipeline = pipeline
        self.connectors = connectors
        self._registry = ContextVar('fde_locations', default=None)
        trust = connectors.trust.model_dump() if connectors else {}
        locations = {name:item.model_dump(exclude_none=True) for name, item in connectors.approved.items()} if connectors else {}
        routing = json.dumps([self.groups, trust, locations], sort_keys=True, separators=(',', ':'))
        if scan_mode not in ('defender', 'pilot'):
            raise ValueError('Expected a file scan mode of defender or pilot.')
        self.scan_required = scan_mode == 'defender'
        self.scan_topic = scan_topic.lower() if self.scan_required else ''
        handoff = 'handoff-v3' if self.scan_required else 'handoff-pilot-v1'
        self.worker_key = identifier(handoff, self.installation, pipeline, self.scan_topic, routing)

    @property
    def registry(self):
        return self._registry.get() or self.connectors

    @contextmanager
    def transaction(self, *, write=False):
        with self.store.transaction(write=write) as state:
            if write and state.get('location_requests'):
                state['location_requests'] = {name:entry for name, entry in state['location_requests'].items()
                                              if entry['expires'] > time()}
            entries = state.get('locations')
            registry = self.connectors.scoped(entries) if self.connectors and entries else self.connectors
            token = self._registry.set(registry)
            try:
                yield state
            finally:
                self._registry.reset(token)

    @staticmethod
    def location_impact(state, name):
        affected = sorted((key, item['revision']) for key, item in state['sources'].items() if item['scope'] == name)
        return dict(sources=len(affected), snapshot=identifier(name, state['locations'][name], affected))

    def location_registry(self):
        require_action('configure_connectors')
        with self.transaction() as state:
            self.access(state)
            trust = self.connectors.trust if self.connectors else ConnectorTrust()
            entries = []
            for name, item in state.get('locations', {}).items():
                active = bool(self.registry and name in self.registry.approved)
                entries.append(dict(name=name, title=item['title'], provider=item['provider'], publisher=item['publisher'],
                                    active=active, target=self.registry.target(name) if active else None,
                                    **self.location_impact(state, name)))
            return dict(revision=state.get('locations_revision', 0), trust=trust.model_dump(), locations=entries)

    def requestable(self, user, actions):
        trust = self.connectors.trust if self.connectors else None
        if not isinstance(trust, ConnectorTrust):
            return {}
        providers = {'sharepoint':trust.sharepoint_host, 'onedrive':trust.onedrive_host}
        if user.owner.split(':')[-1] in trust.github_users:
            providers['github'] = trust.github_installation
        return {key:host for key, host in providers.items() if host and self.audiences(key, actions)}

    def request_binding(self, provider, publisher):
        trust = self.connectors.trust if self.connectors else None
        if not trust:
            return None
        if provider == 'github':
            number = trust.github_users.get(publisher)
            return identifier(provider, trust.github_installation, publisher, number) if number else None
        host = trust.onedrive_host if provider == 'onedrive' else trust.sharepoint_host
        return identifier(provider, host) if host else None

    def resolve_location(self, lookup):
        libraries = isinstance(lookup, SiteLookup)
        with self.transaction() as state:
            user, actions = self.access(state)
            provider = 'sharepoint' if libraries else lookup.provider
            publisher = user.owner.split(':')[-1]
            boundary = self.requestable(user, actions).get(provider)
            binding = self.request_binding(provider, publisher) if boundary else None
            if not binding or not lookup.reviewed:
                raise HTTPException(403, 'Review an enabled provider before checking a location.')
        try:
            if libraries:
                target = self.connectors.site_libraries(lookup, user)
            elif provider == 'github':
                target = self.connectors.lookup_repository(lookup, user)
            else:
                target = self.connectors.lookup_drive(lookup, user)
                target.update(download_host=boundary, permission='Sites.Selected' if provider == 'sharepoint' else 'Files.SelectedOperations.Selected')
        except Exception:
            raise HTTPException(503, 'Cannot verify the selected location. Check its grant and your access.') from None
        with self.transaction() as state:
            current, actions = self.access(state)
            if (current.owner != user.owner or provider not in self.requestable(current, actions)
                    or self.request_binding(provider, publisher) != binding):
                raise conflict()
            if libraries:
                return target
        return dict(target=target, snapshot=identifier(user.owner, binding, lookup.model_dump(), target))

    def request_location(self, request):
        if not request.reviewed or not request.title.strip() or not request.title.isprintable():
            raise HTTPException(422, 'Review the location and enter a name.')
        public_question(request.title)
        result = self.resolve_location(request.lookup)
        if request.snapshot != result['snapshot']:
            raise conflict()
        provider = request.lookup.provider
        with self.transaction(write=True) as state:
            user, actions = self.access(state)
            publisher = user.owner.split(':')[-1]
            binding = self.request_binding(provider, publisher)
            if (provider not in self.requestable(user, actions)
                    or identifier(user.owner, binding, request.lookup.model_dump(), result['target']) != request.snapshot):
                raise conflict()
            target = result['target'].copy()
            checked = {}
            if provider == 'github':
                checked['git'] = target.pop('git')
            elif request.lookup.site_url:
                checked['library'] = target.pop('library')
            pending = state.setdefault('location_requests', {})
            if any(entry['publisher'] == publisher and entry['target'] == target for entry in pending.values()):
                raise conflict()
            if any(location.provider == provider and location.publisher == publisher and
                   all(getattr(location, key) == value for key, value in target.items())
                   for location in self.registry.approved.values()):
                raise conflict()
            name = 'loc-'+uuid4().hex
            entry = dict(name=name, provider=provider, title=request.title.strip(), publisher=publisher, binding=binding,
                         target=target, expires=int(time())+LOCATION_REQUEST_SECONDS, **checked)
            pending[name] = entry
            return dict(name=name, expires=entry['expires'])

    def request_current(self, state, entry):
        if entry['provider'] == 'github' and not entry.get('git'):
            return False
        allowed = self.policy(state).personal_sources if entry['provider'] == 'onedrive' else bool(self.groups)
        return allowed and entry['binding'] == self.request_binding(entry['provider'], entry['publisher'])

    def pending_locations(self, state, user, actions):
        result = []
        for entry in state.get('location_requests', {}).values():
            mine = entry['publisher'] == user.owner.split(':')[-1]
            if entry['expires'] <= time() or not mine and 'configure_connectors' not in actions:
                continue
            visible = {key:entry[key] for key in ('name', 'title', 'provider', 'publisher', 'expires')}
            current = self.request_current(state, entry)
            if current:
                visible['target'] = {**entry['target'], **{key:entry[key] for key in ('git', 'library') if key in entry}}
            result.append(dict(visible, mine=mine, current=current, snapshot=identifier(self.installation, entry)))
        return result

    def dismiss_location(self, name, command):
        with self.transaction(write=True) as state:
            user, actions = self.access(state)
            entries = self.pending_locations(state, user, actions)
            if not command.reviewed or not any(entry['name'] == name and entry['snapshot'] == command.snapshot for entry in entries):
                raise unavailable()
            del state['location_requests'][name]
        return dict(name=name, removed=True)

    def register_location(self, request):
        require_action('configure_connectors')
        location = request.location
        if not request.reviewed or not self.connectors or not self.connectors.trust.allows(location):
            raise HTTPException(403, 'This provider boundary is not approved for the installation.')
        public_question(location.title)
        with self.transaction(write=True) as state:
            user, _ = self.access(state)
            pending = state.get('location_requests', {})
            if request.request_snapshot is not None or location.name in pending:
                entry = pending.get(location.name)
                if (not entry or entry['expires'] <= time() or not self.request_current(state, entry)
                        or entry['publisher'] == user.owner.split(':')[-1]
                        or request.request_snapshot != identifier(self.installation, entry)
                        or any(getattr(location, key) != entry[key] for key in ('provider', 'title', 'publisher'))
                        or any(getattr(location, key) != value for key, value in entry['target'].items())):
                    raise conflict()
                if location.provider == 'sharepoint' and location.model_dump(exclude_none=True).get('library') != entry.get('library'):
                    raise conflict()
                del pending[location.name]
            entries = state.setdefault('locations', {})
            if (request.revision != state.get('locations_revision', 0) or location.name in entries
                    or location.name in self.connectors.approved):
                raise conflict()
            entries[location.name] = location.model_dump(exclude_none=True)
            state['locations_revision'] = request.revision+1
        return dict(name=location.name, revision=request.revision+1)

    def revoke_location(self, name, command):
        require_action('configure_connectors')
        with self.transaction(write=True) as state:
            self.access(state)
            if (not command.reviewed or state.get('locations_revision') != command.revision or name not in state.get('locations', {})
                    or command.snapshot != self.location_impact(state, name)['snapshot']):
                raise conflict()
            for key, row in list(state['sources'].items()):
                if row['scope'] == name:
                    self.retire(state, row)
                    del state['sources'][key]
            del state['locations'][name]
            state['locations_revision'] += 1
        return dict(name=name, revision=command.revision+1)

    def intake_status(self):
        return self.store.worker_status(self.worker_key)

    def scan_check_status(self, state):
        if not self.scan_required:
            return dict(status='deferred', revision=0)
        check = state.get('scan_check')
        if not check:
            return dict(status='not_run', revision=0)
        result = {name:check[name] for name in ('status', 'revision', 'started', 'expires', 'finished') if name in check}
        result['cleanup_pending'] = (any(item['id'] == check['id'] for item in state['retired'])
                                     or any(item['source'] == check['id'] for item in state.get('staging', {}).values()))
        if check['worker'] != self.worker_key:
            result['status'] = 'configuration_changed'
        elif check['status'] in ('uploading', 'waiting') and time() >= check['expires']:
            result['status'] = 'expired'
        elif check['status'] == 'delivered':
            ref = check.get('copy') or {}
            if (not self.scan_topic or not ref.get('key', '').startswith(check['id']+'/1/')
                    or not ref.get('etag') or not ref.get('digest') or ref['digest'] != check.get('digest')
                    or not check['started'] <= check.get('finished', 0) < check['expires']):
                result['status'] = 'unverified'
        return result

    def delivery_verified(self, state):
        result = self.scan_check_status(state)
        return result['status'] == 'delivered' and not result['cleanup_pending']

    def require_delivery(self, state, receipt=None):
        if not self.scan_required:
            return
        if not self.delivery_verified(state) or receipt is not None and state['scan_check']['id'] != receipt:
            raise HTTPException(503, 'Uploads paused until an administrator verifies Defender delivery and cleanup.')
        return state['scan_check']['id']

    def uploaded_copy(self, ref):
        if self.scan_required:
            return dict(copy=ref, state='Quarantined', received_at=int(time()))
        return dict(copy=ref, state='Uploaded', integrity=identifier('pilot-copy', ref['key'], ref['etag'], ref['digest']))

    def files_eligible(self, row):
        return bool(row['files']) and all(ingestion.eligible_state(item, row['version'], scan_required=self.scan_required)
                                         and verified_copy(item, row['version']) for item in row['files'])

    def policy_changed(self, row):
        incompatible = ('Uploaded',) if self.scan_required else ('Cleared', 'Quarantined')
        return any(item['state'] in incompatible for item in row['files'])

    def start_scan_check(self, command):
        require_action('configure_connectors')
        if not self.scan_required:
            raise HTTPException(409, 'File scanning is deferred for this pilot.')
        with self.transaction(write=True) as state:
            self.access(state)
            previous = self.scan_check_status(state)
            if (not command.reviewed or previous['revision'] != command.revision or previous.get('cleanup_pending')
                    or previous['status'] in ('uploading', 'waiting')):
                raise HTTPException(409, 'Confirm the current scan check after cleanup finishes.')
            worker = self.intake_status()
            if not self.scan_topic or not worker['online'] or not worker['receipts']:
                raise HTTPException(503, 'The scan results listener is unavailable.')
            started = int(time())
            source = uuid4().hex
            data = f'FDE synthetic scan delivery check\n{uuid4().hex}\n'.encode('ascii')
            transfer = self.originals.reserve(state, source, 1, [len(data)])
            transfer['expires'] = started + SCAN_NOTICE_SECONDS
            state['scan_check'] = dict(status='uploading', id=source, revision=command.revision+1, worker=self.worker_key,
                                       started=started, expires=transfer['expires'], digest=hashlib.sha256(data).hexdigest())
        try:
            ref = self.originals.store(source, 1, data, transfer=transfer)
            with self.transaction(write=True) as state:
                check = state['scan_check']
                if check['id'] != source or check['worker'] != self.worker_key or check['digest'] != ref['digest']:
                    raise conflict()
                self.originals.commit(state, transfer, [ref])
                check.update(status='waiting', copy=ref)
                state['retired'].append(dict(id=source, version=1, originals=[ref], analysis=None, index=None,
                                             retry_after=check['expires']))
                return self.scan_check_status(state)
        except Exception:
            with self.transaction(write=True) as state:
                pending = state.get('staging', {}).get(transfer['ticket'])
                if pending == transfer and state['scan_check']['id'] == source:
                    pending.update(closed=True, expires=int(time())+60)
                    state['scan_check'].update(status='upload_failed', finished=int(time()))
            raise HTTPException(503, 'Scan check upload not confirmed. Refresh processing status.') from None

    def record_scan_check(self, state, check, data):
        ref = check['copy']
        verdict = scan_verdict(data, ref, check['digest'])
        if check['worker'] != self.worker_key or verdict == 'unmatched':
            return False
        if check['status'] == 'waiting':
            if time() >= check['expires'] or verdict == 'delayed':
                return True
        elif check['status'] != 'delivered' or verdict == 'clean':
            return True
        check.update(status='delivered' if verdict == 'clean' else 'rejected', finished=int(time()))
        for item in state['retired']:
            if item['id'] == check['id'] and not item.get('attempts'):
                item['retry_after'] = 0
        return True

    def processing_status(self):
        require_action('configure_connectors')
        with self.transaction() as state:
            self.access(state)
            rows = state['sources'].values()
            waiting = [entry for row in rows for entry in row['files'] if entry['state'] == 'Quarantined']
            pending = list(state.get('staging', {}).values())
            retired = retired_versions(state)
            checked = int(time())
            return dict(checked=checked, worker=self.intake_status(), scan_required=self.scan_required,
                        scan_check=self.scan_check_status(state),
                        quarantined=len(waiting),
                        overdue=sum(checked-entry.get('received_at', 0) >= SCAN_NOTICE_SECONDS for entry in waiting),
                        publishing=sum(bool(row.get('job')) for row in rows),
                        transfers=len(pending), abandoned=sum(bool(item.get('closed')) or item['expires'] <= checked for item in pending),
                        cleanup=len(retired), retrying=sum(bool(item.get('attempts')) for item in retired))

    @staticmethod
    def next_cleanup(state, *, analysis):
        return next((item for item in state['retired'] if bool(item.get('analysis')) == analysis
                     and item.get('retry_after', 0) <= time()), None)

    def defer_cleanup(self, item):
        with self.transaction(write=True) as state:
            if item not in state['retired']:
                return
            target = state['retired'].pop(state['retired'].index(item))
            attempts = min(target.get('attempts', 0)+1, 7)
            target.update(attempts=attempts, retry_after=int(time())+min(30*2**(attempts-1), 1800))
            state['retired'].append(target)

    def require_intake(self, state, provider, files):
        status = self.intake_status()
        if not (status['online'] and status['ingestion'] and (not self.scan_required or status['receipts'])):
            raise HTTPException(503, 'Upload paused. Check the ingestion worker and its queues.')
        receipt = self.require_delivery(state)
        for item in files:
            if provider == 'github' and not item['path'].lower().endswith(tuple(ingestion.IMAGES)):
                continue
            if not item['path'].lower().endswith('.csv') and not status['photos' if item.get('image_kind') == 'photo' else 'documents']:
                raise HTTPException(503, 'Upload paused. Check Content Understanding permissions and model defaults.')
        return receipt

    def policy(self, state):
        return ConnectorPolicy(**state['policy'])

    def authorize_retrievals(self, user, selection):
        if (user.expires <= time() or not user.owner.startswith(self.installation+':') or EnterpriseEntra.USER not in user.roles):
            raise unavailable()
        with self.transaction() as state:
            for key, revision in selection.items():
                self.authorized(state, user, key, revision)

    def versions(self):
        with self.transaction() as state:
            return {'learn': 0, **{key: row['revision'] for key, row in state['sources'].items() if row['status'] == 'Ready'}}

    def saved(self, user):
        with self.transaction() as state:
            return dict(sorted(state['collections'].get(user.owner, {}).items()))

    def remember(self, user, name, selection, *, topic=None):
        with self.transaction(write=True) as state:
            saved = state['collections'].setdefault(user.owner, {})
            if selection is None:
                saved.pop(name, None)
                return
            for key, revision in selection.items():
                if key != 'learn':
                    self.authorized(state, user, key, revision)
            saved[name] = dict(sources=selection, learn_topic=topic) if topic else selection

    def set_policy(self, change):
        require_action('configure_connectors')
        with self.transaction(write=True) as state:
            if change.revision != self.policy(state).revision:
                raise conflict()
            state['policy'] = dict(revision=change.revision+1, personal_sources=change.personal_sources)
            if not change.personal_sources:
                pending = state.get('location_requests', {})
                for key in list(pending):
                    if pending[key]['provider'] == 'onedrive':
                        del pending[key]
                for row in state['sources'].values():
                    if row['audience'] == 'personal' and row['status'] not in ('Draft', 'Paused'):
                        self.pause(state, row)
            return self.policy(state)

    def access(self, state):
        check_access()
        user = current_user.get()
        if not user or not user.owner.startswith(self.installation + ':'):
            raise unavailable()
        return user, permissions(user, personal_sources=self.policy(state).personal_sources)

    def locations(self, provider, owner):
        if provider == 'folder':
            return {UPLOAD: PROVIDERS['folder']['locations'][UPLOAD]}
        return self.registry.locations(provider, owner) if self.registry else {}

    def audiences(self, key, actions):
        return [kind for kind in audiences(key, actions) if kind != 'group' or self.groups]

    def view(self, row, *, review=False, owner=None):
        output = {key: row[key] for key in ('id', 'provider', 'name', 'audience', 'group_id', 'revision', 'status',
                                            'refresh', 'scope', 'last_success')}
        locations = self.locations(row['provider'], row['owner'])
        if personal_repository(row):
            locations = {UPLOAD: 'Personal GitHub snapshot'}
        current = row['scope'] in locations
        if current and row['binding']:
            current = self.registry.binding(row['provider'], row['scope'], row['owner']) == row['binding']
        if row['status'] == 'Awaiting approval':
            current = current and row.get('requested') == fingerprint(row, self.groups)
        elif row['approved_scope']:
            current = current and row['approved_scope'] == fingerprint(row, self.groups)
        group = self.groups.get(row['group_id']) if current else None
        if group:
            output['group_object_id'] = group
        if review:
            output['requester'] = row['owner'].split(':')[-1]
            locations = {row['scope']: locations[row['scope']] if current else 'Unavailable'}
        if row['files']:
            output['folder'] = dict(root=row['files'][0]['path'].split('/')[0], version=row['version'],
                                    size=sum(item['size'] for item in row['files']), count=len(row['files']),
                                    group=group)
            if not review:
                output['files'] = [{key: item.get(key) for key in ('position', 'version', 'path', 'size', 'digest',
                                    'image_kind', 'state', 'reason')} for item in row['files']]
                if row['status'] == 'Quarantined':
                    output['scan_delayed'] = any(item['state'] == 'Quarantined' and
                                                 time() - item.get('received_at', 0) >= SCAN_NOTICE_SECONDS for item in row['files'])
                if row['status'] == 'Analyzing' and not row.get('lease'):
                    output['handoff'] = 'pending' if row.get('dispatch') else 'queued'
        action_row = dict(row, scope=UPLOAD) if row['files'] else row
        actions = ('approve', 'return') if review else (*owner_actions(action_row), 'disconnect')
        if not review and current and row['binding'] and row['approved_scope'] and row['status'] in (
                'Configuring', 'Ready', 'Rejected', 'Processing failed', 'Scan complete', 'Ready to process', 'Quarantined'):
            actions = ('sync', *(name for name in actions if name != 'check'))
        receipt = index_receipt(row) if self.files_eligible(row) else None
        ready = receipt is not None
        changed = self.policy_changed(row)
        if owner and (changed or row['approved_scope'] and not current or
                      row['binding'] and row['files'] and (not self.registry or not self.registry.entitled(row, owner))):
            for field in ('files', 'folder', 'scan_delayed', 'handoff', 'group_object_id'):
                output.pop(field, None)
            actions = tuple(action for action in actions if action in ('pause', 'revise', 'sync', 'disconnect'))
            output.update(status='Refresh required', last_success=None)
            return dict(output, locations=locations, actions=actions, searchable=False,
                        sync_status='File policy changed' if changed else 'Access or version changed')
        if owner and row['status'] == 'Processing failed' and 'failed_position' in row:
            output['failed_position'] = row['failed_position']
        if row['binding'] and current:
            output['target'] = self.registry.target(row['scope'])
            if owner and row['provider'] == 'github' and row['files']:
                output['commit'] = row['files'][0]['commit']
        elif personal_repository(row):
            output['target'] = row['origin']
            output['commit'] = row['origin']['commit']
            actions = tuple(action for action in actions if action != 'revise')
        elif review and not current:
            actions = ('return',)
        if ready and owner and owner.owner == row['owner'] and not review:
            output['search'] = dict(service=receipt['service'], index=receipt['index'], chunks=sum(receipt['chunks']))
            if row.get('graphs'):
                entity = row['graphs'].get('entity')
                output['search']['graphs'] = dict(topic=bool(row['graphs'].get('topic')), entity='off' if entity is None else
                                                  entity if entity in ('building', 'failed', 'skipped') else 'ready')
            if receipt.get('checked_at'):
                output['search']['checked_at'] = receipt['checked_at']
            if EnterpriseEntra.USER in owner.roles and (row['audience'] == 'personal' or self.groups.get(row['group_id']) in owner.groups):
                actions = (*actions, 'verify-index')
            for item, count in zip(output['files'], receipt['chunks'], strict=True):
                item['chunks'] = count
        return dict(output, locations=locations, actions=actions, searchable=ready, sync_status='Verified' if ready else 'Not synced')

    def listing(self):
        with self.transaction() as state:
            user, actions = self.access(state)
            providers = {}
            approved = []
            for key, provider in PROVIDERS.items():
                locations = self.locations(key, user.owner)
                choices = self.audiences(key, actions) if locations else []
                if choices and key != 'folder':
                    for name in locations:
                        if name in state.get('locations', {}):
                            approved.append(dict(name=name, provider=key, title=state['locations'][name]['title'],
                                                 target=self.registry.target(name), snapshot=self.registry.binding(key, name, user.owner)))
                copies = 'Originals in Azure Blob Storage, extracted evidence and a separate Azure AI Search index per version.'
                cost = 'Blob storage, embeddings and Search capacity.'
                if self.scan_required:
                    cost += ' Malware scanning.'
                cost += ' Content Understanding for images.' if key == 'github' else ' Content Understanding for documents and images.'
                providers[key] = dict(title=provider['title'], audiences=choices, refresh=['manual'],
                                      access=provider['access'], cost=cost, copies=copies)
            sources, approvals = [], []
            for row in state['sources'].values():
                if owner_allowed(row, user, actions):
                    sources.append(self.view(row, owner=user))
                elif (row['owner'] != user.owner and row['status'] == 'Awaiting approval' and row['audience'] == 'group'
                      and 'configure_connectors' in actions):
                    approvals.append(self.view(row, review=True))
            limits = dict(files=ingestion.MAX_FOLDER_FILES, per_file=ingestion.MAX_UPLOAD_BYTES, total=ingestion.MAX_FOLDER_BYTES)
            return dict(offline=False, providers=providers, sources=sources, approvals=approvals, upload_limits=limits,
                        repository_policy=repository_policy(),
                        scan_required=self.scan_required, delivery_verified=self.delivery_verified(state),
                        requestable=self.requestable(user, actions), location_requests=self.pending_locations(state, user, actions),
                        approved_locations=approved,
                        groups={key: GROUPS[key] for key in self.groups} if actions & {'publish_shared', 'configure_connectors'} else {})

    def source(self, state, key, revision):
        user, actions = self.access(state)
        row = state['sources'].get(key)
        if not row or not owner_allowed(row, user, actions):
            raise unavailable()
        if row['revision'] != revision:
            raise conflict()
        return row

    def import_repository(self, request):
        with self.transaction(write=True) as state:
            user, actions = self.access(state)
            if 'add_personal' not in actions:
                raise HTTPException(403, 'Personal sources are disabled.')
            files = [dict(position=position, version=1, path=item.path, size=item.size, digest=item.digest,
                          blob=item.blob, original_blob=item.original_blob, commit=request.commit, image_kind='document', state='Pending')
                     for position, item in enumerate(request.files)]
            self.require_intake(state, 'github', files)
            key = uuid4().hex
            name = request.repository.split('/')[1][:72]
            public_question(name)
            row = dict(id=key, owner=user.owner, provider='github', status='Awaiting upload', revision=1,
                       version=1, files=files, name=name, audience='personal', group_id=None, refresh='manual',
                       scope=UPLOAD, binding=None, approved_by=None, last_success=None, tables=[],
                       origin=request.model_dump(include={'repository', 'branch', 'folder', 'commit'}))
            row['approved_scope'] = fingerprint(row, self.groups)
            state['sources'][key] = row
            return self.view(row)

    def authorize(self, data, *, location=None):
        with self.transaction(write=True) as state:
            user, actions = self.access(state)
            choices = self.audiences(data.provider, actions)
            available = self.locations(data.provider, user.owner)
            if data.authorize_sample or not choices or not available:
                raise HTTPException(403, 'An approved Azure provider is required.')
            binding = None
            if location is not None:
                if location not in available or location not in state.get('locations', {}):
                    raise unavailable()
                binding = self.registry.binding(data.provider, location, user.owner)
                if data.snapshot != binding:
                    raise conflict()
            key = uuid4().hex
            row = dict(id=key, owner=user.owner, provider=data.provider, status='Draft', revision=1, version=1, files=[],
                       name='', audience=choices[0], group_id=None, refresh='manual', scope=location, binding=binding,
                       approved_by=None, approved_scope=None, last_success=None)
            state['sources'][key] = row
            return self.view(row)

    def save(self, key, edit):
        with self.transaction(write=True) as state:
            row = self.source(state, key, edit.revision)
            user, actions = self.access(state)
            if row['status'] != 'Draft':
                raise conflict()
            if edit.audience not in audiences(row['provider'], actions):
                raise HTTPException(403, 'This audience is not available.')
            if (edit.scope not in self.locations(row['provider'], user.owner)
                    or edit.refresh != 'manual'
                    or (edit.group_id not in self.groups if edit.audience == 'group' else edit.group_id is not None)):
                raise HTTPException(422, 'Choose an approved location, group and refresh interval.')
            public_question(edit.name)
            validate_manifest(edit)
            version = edit.revision + 1
            files = [dict(entry.model_dump(), position=number, version=version, state='Pending')
                     for number, entry in enumerate(edit.files or [])]
            binding = self.registry.binding(row['provider'], edit.scope, user.owner) if edit.scope != UPLOAD else None
            row.update(edit.model_dump(exclude={'files', 'synthetic'}), version=version, revision=version, files=files, binding=binding)
            return self.view(row)

    def scope(self, row):
        if (not row['approved_scope'] or row['approved_scope'] != fingerprint(row, self.groups)
                or not personal_repository(row) and row['scope'] not in self.locations(row['provider'], row['owner'])):
            raise unavailable()
        if row['scope'] != UPLOAD and row['binding'] != self.registry.binding(row['provider'], row['scope'], row['owner']):
            raise unavailable()
        if row['audience'] == 'group':
            if row['approved_by'] in (None, row['owner']) or row['group_id'] not in self.groups:
                raise unavailable()
            acl = 'group:' + self.groups[row['group_id']]
        else:
            acl = 'user:' + row['owner']
        return Scope(self.installation, row['id'], row['version'], acl, self.pipeline)

    def pause(self, state, row):
        invalidate(state, row['id'])
        row.pop('receipt', None)
        row.pop('dispatch', None)
        row.update(status='Paused', job=None, last_success=None, revision=row['revision']+1)

    def retire(self, state, row):
        invalidate(state, row['id'])
        row.pop('receipt', None)
        row.pop('dispatch', None)
        originals = [entry['copy'] for entry in row['files'] if entry.get('copy')]
        if originals or row.get('index') or row.get('analysis'):
            state['retired'].append(dict(id=row['id'], version=row['version'], originals=originals,
                                         index=row.get('index'), scope=row.get('published_scope'), analysis=row.get('analysis')))

    def change(self, key, action, command):
        if action == 'sync':
            return self.sync(key, command)
        with self.transaction(write=True) as state:
            user, actions = self.access(state)
            review = action in ('approve', 'return')
            if review:
                row = state['sources'].get(key)
                if ('configure_connectors' not in actions or not row or row['owner'] == user.owner
                        or row['status'] != 'Awaiting approval' or row['audience'] != 'group'):
                    raise unavailable()
                if command.revision != row['revision']:
                    raise conflict()
            else:
                row = self.source(state, key, command.revision)
                if action == 'disconnect':
                    self.retire(state, row)
                    del state['sources'][key]
                    return dict(id=key, status='Disconnected')
                if personal_repository(row) and action not in ('pause', 'resume'):
                    raise conflict()
                if action not in owner_actions(dict(row, scope=UPLOAD) if row['files'] else row):
                    raise conflict()
            if action == 'pause':
                self.pause(state, row)
                return self.view(row, owner=user)
            row['revision'] += 1
            if action in ('submit', 'approve'):
                if (not command.reviewed or not any(char.isalnum() for char in row['name'])
                        or row['scope'] not in self.locations(row['provider'], row['owner'])
                        or row['audience'] == 'group' and row['group_id'] not in self.groups):
                    raise HTTPException(422, 'Review a complete source before activation.')
                if action == 'submit' and row['audience'] == 'group':
                    row.update(status='Awaiting approval', requested=fingerprint(row, self.groups))
                else:
                    scope = fingerprint(row, self.groups)
                    if review and row.get('requested') != scope:
                        raise conflict()
                    row.update(status='Awaiting upload' if row['scope'] == UPLOAD else 'Configuring',
                               approved_scope=scope, approved_by=user.owner if review else None)
                    self.scope(row)
            elif action in ('withdraw', 'return', 'revise'):
                self.retire(state, row)
                row.update(status='Draft', approved_by=None, approved_scope=None, job=None, index=None, analysis=None, published_scope=None,
                           version=row['revision'], last_success=None, files=[], origin=None, tables=[])
            elif action == 'resume':
                self.scope(row)
                row['status'] = folder_status(row['files']) if row['files'] else 'Configuring'
            else:
                raise conflict()
            if review:
                return dict(id=key, revision=row['revision'], status=row['status'])
            return self.view(row, owner=user)

    def check_location(self, key, revision, name):
        def draft(state):
            row = self.source(state, key, revision)
            if (row['status'] != 'Draft' or row['provider'] == 'folder' or not self.registry
                    or name not in self.locations(row['provider'], row['owner'])):
                raise unavailable()
            binding = self.registry.binding(row['provider'], name, row['owner'])
            return dict(row, scope=name, binding=binding)

        with self.transaction() as state:
            row = draft(state)
            registry = self.registry
        try:
            items = registry.items(row, current_user.get())
        except ingestion.IngestionError as error:
            if str(error) in ('invalid_source_manifest', 'invalid_path', 'unsupported_source_item', 'incomplete_source'):
                raise HTTPException(422, 'Incomplete or unsupported location.') from None
            raise HTTPException(503, 'Location access could not be verified.') from None
        except Exception:
            raise HTTPException(503, 'Location access could not be verified.') from None
        with self.transaction() as state:
            if draft(state)['binding'] != row['binding']:
                raise conflict()
        return dict(files=len(items), size=sum(item['size'] for item in items))

    def remote_inventory(self, key, revision):
        with self.transaction() as state:
            row = self.source(state, key, revision)
            registry = self.registry
            if not registry or 'sync' not in self.view(row)['actions']:
                raise conflict()
            self.scope(row)
        try:
            items = registry.items(row, current_user.get())
        except Exception:
            raise HTTPException(409, 'Source changed, is inaccessible or is not supported.') from None
        with self.transaction() as state:
            self.scope(self.source(state, key, revision))
        return row, items, identifier(key, revision, row['owner'], row['binding'], row['approved_scope'], items), registry

    def sync_manifest(self, key, revision):
        row, items, snapshot, _ = self.remote_inventory(key, revision)
        files = [dict(path=item['path'], size=item['size'], state='Pending') for item in items]
        previous = {item['path']:item for item in row.get('origin') or []}
        current = {item['path']:item for item in items}
        changed = sum(previous[path] != current[path] for path in previous.keys() & current.keys())
        changes = dict(added=len(current.keys()-previous.keys()), changed=changed, removed=len(previous.keys()-current.keys()))
        return dict(id=key, revision=revision, snapshot=snapshot, files=files, changes=changes,
                    unchanged=bool(index_receipt(row) and self.files_eligible(row) and items and row['origin'] == items),
                    withdraw=not files and bool(row['files']), commit=items[0].get('commit') if items and row['provider'] == 'github' else None)

    def sync(self, key, command):
        if not command.reviewed or not command.snapshot:
            raise conflict()
        row, expected, snapshot, registry = self.remote_inventory(key, command.revision)
        if command.snapshot != snapshot:
            raise conflict()
        if index_receipt(row) and self.files_eligible(row) and expected and row['origin'] == expected:
            return dict(id=key, revision=row['revision'], status='Ready', unchanged=True)
        if not expected and not row['files']:
            raise HTTPException(422, 'No supported files in the approved location.')
        version = row['revision']+1
        transfer = None
        if expected:
            with self.transaction(write=True) as state:
                self.scope(self.source(state, key, command.revision))
                receipt = self.require_intake(state, row['provider'], expected)
                transfer = self.originals.reserve(state, key, version, [item['size'] for item in expected])

        def check_transfer():
            with self.transaction() as state:
                self.scope(self.source(state, key, command.revision))
                self.require_delivery(state, receipt)
                if state.get('staging', {}).get(transfer['ticket']) != transfer or time() >= transfer['expires']:
                    raise conflict()

        user = current_user.get()
        files = []
        try:
            items = registry.items(row, user, download=True, expected=expected, authorize=check_transfer) if expected else []
            if [{key:value for key, value in item.items() if key != 'data'} for item in items] != expected:
                raise ingestion.IngestionError('source_changed')
            for position, item in enumerate(items):
                data = item.pop('data')
                if len(data) != item['size']:
                    raise ingestion.IngestionError('content_mismatch')
                if row['provider'] != 'github':
                    ingestion.check_signature(ingestion.validate_input(item['path'], data), data)
                check_transfer()
                ref = self.originals.store(key, version, data, transfer=transfer, position=position)
                files.append(dict(position=position, version=version, path=item['path'], size=ref['size'], digest=ref['digest'],
                                  image_kind='document', commit=item.get('commit'), **self.uploaded_copy(ref)))
            if items != registry.items(row, user):
                raise ingestion.IngestionError('source_changed')
        except Exception as error:
            if transfer:
                self.originals.discard(self, transfer)
            if isinstance(error, HTTPException) and error.status_code == 503:
                raise
            raise HTTPException(409, 'Source changed, is inaccessible or is not supported.') from None
        try:
            with self.transaction(write=True) as state:
                source = self.source(state, key, command.revision)
                self.scope(source)
                if transfer:
                    self.require_delivery(state, receipt)
                    self.originals.commit(state, transfer, [item['copy'] for item in files])
                self.retire(state, source)
                source.update(files=files, origin=items, version=version, revision=version, job=None,
                              status=folder_status(files) if files else 'Configuring',
                              last_success=None, tables=[], analysis=None, index=None, published_scope=None)
                source['approved_scope'] = fingerprint(source, self.groups)
                return self.view(source)
        except HTTPException:
            if transfer:
                self.originals.discard(self, transfer)
            raise

    def pending(self, state, key, revision, position):
        row = self.source(state, key, revision)
        self.scope(row)
        if (row['scope'] != UPLOAD or row['status'] != 'Awaiting upload' or not 0 <= position < len(row['files'])
            or row['files'][position]['state'] != 'Pending' or self.policy_changed(row)):
            raise conflict()
        return row['files'][position]

    def upload_size(self, key, revision, position):
        with self.transaction() as state:
            entry = self.pending(state, key, revision, position)
            row = state['sources'][key]
            self.require_intake(state, row['provider'], row['files'])
            return entry['size']

    def quarantine(self, key, revision, position, data):
        with self.transaction(write=True) as state:
            entry = self.pending(state, key, revision, position)
            if entry['size'] != len(data) or entry['digest'] != hashlib.sha256(data).hexdigest():
                raise HTTPException(422, [dict(index=position, reason='content_mismatch')])
            row = state['sources'][key]
            try:
                if personal_repository(row):
                    check_repository_file(entry['path'], data, entry['blob'])
                else:
                    ingestion.check_signature(ingestion.validate_input(entry['path'], data), data)
            except ingestion.IngestionError as error:
                raise HTTPException(422, [dict(index=position, reason=str(error))]) from None
            receipt = self.require_intake(state, row['provider'], [entry])
            transfer = self.originals.reserve(state, key, entry['version'], [len(data)])
        ref = self.originals.store(key, entry['version'], data, transfer=transfer)
        try:
            with self.transaction(write=True) as state:
                target = self.pending(state, key, revision, position)
                self.require_delivery(state, receipt)
                self.originals.commit(state, transfer, [ref])
                target.update(self.uploaded_copy(ref))
                row = state['sources'][key]
                row.update(revision=revision+1, status=folder_status(row['files']))
                return self.view(row)
        except HTTPException:
            self.originals.discard(self, transfer)
            raise

    def record_event(self, raw, topic):
        if not self.scan_required:
            raise ingestion.IngestionError('unexpected_scan_source')
        data = scan_payload(raw, topic)
        if self.scan_topic and self.scan_topic != topic.lower():
            raise ingestion.IngestionError('unexpected_scan_source')
        prefix = f'https://{self.store.account}.blob.core.windows.net/originals/{self.store.partition}/'
        if not data['blobUri'].startswith(prefix):
            return False
        key = data['blobUri'][len(prefix):]
        with self.transaction(write=True) as state:
            if self.originals.in_progress(state, key):
                return None
            check = state.get('scan_check')
            if check and check.get('copy', {}).get('key') == key:
                return self.record_scan_check(state, check, data)
            row = state['sources'].get(key.split('/')[0])
            if not row:
                return False
            for entry in row['files']:
                ref = entry.get('copy')
                if not ref or ref['key'] != key:
                    continue
                verdict = scan_verdict(data, ref, entry['digest'])
                if verdict == 'unmatched':
                    return False
                if entry['state'] == 'Quarantined' and verdict == 'delayed':
                    return True
                if verdict != 'clean':
                    self.retire(state, row)
                    for item in row['files']:
                        item.pop('copy', None)
                        item.pop('proof', None)
                        item.update(state='Rejected', reason='scan_not_cleared' if item is entry else 'version_withdrawn')
                    row.update(status='Rejected', revision=row['revision']+1, job=None, last_success=None,
                               tables=[], analysis=None, index=None, published_scope=None)
                    return True
                if entry['state'] == 'Quarantined':
                    entry.update(state='Cleared', proof=identifier(ref['key'], ref['etag'], ref['digest']))
                else:
                    return True
                if row['status'] not in ('Paused', 'Awaiting upload'):
                    row.update(status=folder_status(row['files']), revision=row['revision']+1)
                return True
            return False

    def authorized(self, state, user, key, revision=None):
        row = state['sources'].get(key)
        if (user.expires <= time() or EnterpriseEntra.USER not in user.roles
                or not user.owner.startswith(self.installation + ':') or not row or row['status'] != 'Ready'
                or not row.get('analysis') or not row['last_success'] or revision is not None and row['revision'] != revision
                or not self.files_eligible(row)):
            raise unavailable()
        scope = self.scope(row)
        if row['index'] != scope.name or not index_receipt(row):
            raise unavailable()
        if row['audience'] == 'personal':
            if user.owner != row['owner'] or not self.policy(state).personal_sources:
                raise unavailable()
        elif self.groups[row['group_id']] not in user.groups:
            raise unavailable()
        if row['binding'] and not self.registry.entitled(row, user):
            raise unavailable()
        return row, scope