"""Skills page: everyone can read the skills in use, the administrator edits a draft and applies it."""

import asyncio
import hashlib
import logging
import re
from threading import Lock
from time import monotonic, time
from typing import Literal
from urllib.parse import quote

import httpx
from fastapi import HTTPException
from pydantic import Field, ValidationError

from .gateway import Input
from .history import pack, unpack
from .identity import check_access, current_user, permissions, require_action
from .ingestion import IngestionError
from .runtime import SourceError
from .skills import MAX_SKILLS, NAME, VENDORS, SkillText, adapt, bundled, overlay
from .vendors import PREFIXES


TABLE = 'FdeSources'
KEEP_VERSIONS = 30
MAX_FILE = 512 * 1024
FRESH = 15
REPOSITORY = r'^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$'
SKILL_PATH = r'^(?:[A-Za-z0-9_@+-][A-Za-z0-9._@+-]*/){0,12}[A-Za-z0-9_-][A-Za-z0-9._-]*\.md$'
UNSUITABLE = 'Remove links, email addresses, IDs and credentials from the skill.'


class Revision(Input):
    revision: int = Field(ge=0, strict=True)


class SkillEdit(Revision):
    action: Literal['save', 'on', 'off', 'remove', 'restore']
    description: str = Field(default='', max_length=1024)
    instructions: str = Field(default='', max_length=20_000)
    vendor: Literal[tuple(VENDORS)] = 'general'


class VendorSwitch(Revision):
    vendor: Literal[tuple(vendor for vendor in PREFIXES if vendor != 'azure')]
    on: bool = Field(strict=True)


class SkillImport(Revision):
    name: str = Field(default='', max_length=64)
    vendor: Literal[tuple(VENDORS)]
    repository: str = Field(pattern=REPOSITORY)
    commit: str = Field(pattern=r'^[0-9a-f]{40}$')
    path: str = Field(max_length=300, pattern=SKILL_PATH)


async def fetch_skill(repository, commit, path):
    """Read one file at a fixed commit from GitHub's public file host. No other host or redirect is followed."""
    url = f'https://raw.githubusercontent.com/{repository}/{commit}/{quote(path)}'
    data = bytearray()
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
            async with client.stream('GET', url) as response:
                if response.status_code != 200:
                    raise HTTPException(422, 'GitHub could not return that skill file.')
                async for part in response.aiter_bytes():
                    data.extend(part)
                    if len(data) > MAX_FILE:
                        raise HTTPException(422, 'That skill file is too large.')
        return data.decode('utf-8')
    except (httpx.HTTPError, UnicodeDecodeError):
        raise HTTPException(422, 'GitHub could not return that skill file.') from None


def checked(**fields):
    try:
        return SkillText(**fields)
    except (ValidationError, SourceError):
        raise HTTPException(422, UNSUITABLE) from None


class SkillStore:
    """`changes` maps a skill name to its text, source and on/off state, on top of the bundled skills."""

    def __init__(self, rows, installation, *, fetch=fetch_skill):
        self.rows, self.fetch = rows, fetch
        self.partition = hashlib.sha256(f'skills:{installation}'.encode()).hexdigest()
        self.lock = Lock()
        self.cached, self.checked, self.off = None, 0, []

    def read(self, row):
        entity = self.rows.get(self.partition, row)
        return unpack(entity) if entity else None

    def current(self):
        return self.read('applied') or dict(version=0, applied=None, name='', changes={})

    def draft(self):
        applied = self.current()
        return self.read('draft') or dict(revision=0, changes=applied['changes'], off=applied.get('off', []))

    def in_use(self):
        """The applied changes to send with a question. A storage problem never blocks a question."""
        if self.cached is None or monotonic() - self.checked > FRESH:
            try:
                applied = self.current()
                changes = applied['changes']
                self.off = applied.get('off', [])
                self.cached = {name: None if not item['on'] else {key: item[key] for key in ('vendor', 'description', 'instructions')}
                               for name, item in changes.items()}
                self.checked = monotonic()
            except Exception:
                logging.getLogger('fde.publication').warning('skills stage=read status=failed')
        return self.cached or {}

    def vendors(self):
        self.in_use()
        return [vendor for vendor in PREFIXES if vendor not in self.off]

    def update(self, revision, change):
        with self.lock:
            draft = self.draft()
            if draft['revision'] != revision:
                raise HTTPException(409, 'The skills changed. Reload before editing.')
            change(draft)
            if len(bundled().keys() | draft['changes'].keys()) > MAX_SKILLS:
                raise HTTPException(422, f'Keep at most {MAX_SKILLS} skills.')
            draft['revision'] += 1
            self.save('draft', draft)
        return draft['revision']

    def save(self, row, record):
        try:
            self.rows.put(self.partition, row, dict(Kind='skills', Updated=int(time()), **pack(record)))
        except IngestionError as error:
            if str(error) == 'chat_too_large':
                raise HTTPException(422, 'The skills take too much space. Remove or shorten some.') from None
            raise

    def edit(self, name, data):
        original = bundled().get(name)

        def change(draft):
            changes = draft['changes']
            item = changes.get(name)
            if data.action == 'save':
                if not item and not original and not NAME.fullmatch(name):
                    raise HTTPException(422, 'Use 3 to 64 lowercase letters, numbers and hyphens for the name.')
                text = checked(vendor=data.vendor, description=data.description, instructions=data.instructions)
                source = (item or original or {}).get('source')
                changes[name] = dict(text.model_dump(), on=item['on'] if item else True, edited=True,
                                     **({'source': source} if source else {}))
            elif not item and not original:
                raise HTTPException(404, 'That skill no longer exists.')
            elif data.action in ('on', 'off'):
                base = item or {key: original[key] for key in ('vendor', 'description', 'instructions', 'source') if key in original}
                changes[name] = dict(base, on=data.action == 'on')
                if original and changes[name]['on'] and not base.get('edited') and base['instructions'] == original['instructions']:
                    del changes[name]
            elif original:
                changes.pop(name, None)
            elif data.action == 'remove':
                del changes[name]
            else:
                raise HTTPException(422, 'Only a built-in skill can be restored.')
        return self.update(data.revision, change)

    async def add(self, data):
        try:
            found = adapt(await self.fetch(data.repository, data.commit, data.path))
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        folder = data.path.split('/')[-2] if '/' in data.path else data.repository.split('/')[1]
        name = data.name or re.sub(r'[^a-z0-9]+', '-', (found['name'] or folder).lower()).strip('-')[:64]
        if not NAME.fullmatch(name):
            raise HTTPException(422, 'Use 3 to 64 lowercase letters, numbers and hyphens for the name.')
        if not found['instructions']:
            raise HTTPException(422, 'Nothing useful is left without commands and links. This skill only runs tools.')
        text = checked(vendor=data.vendor, description=found['description'] or name.replace('-', ' '), instructions=found['instructions'])
        source = dict(repository=data.repository, commit=data.commit, path=data.path)

        def change(draft):
            changes = draft['changes']
            known = changes.get(name) or bundled().get(name)
            if known and {key: (known.get('source') or {}).get(key) for key in ('repository', 'path')} != {
                    key: source[key] for key in ('repository', 'path')}:
                raise HTTPException(422, f'A different skill is already named {name}. Choose another name.')
            changes[name] = dict(text.model_dump(), on=known.get('on', True) if known else True, source=source)
        revision = await asyncio.to_thread(self.update, data.revision, change)
        return dict(name=name, revision=revision, removed=found['removed'])

    def discard(self, revision):
        def change(draft):
            applied = self.current()
            draft.update(changes=applied['changes'], off=applied.get('off', []))
        return self.update(revision, change)

    def switch(self, data):
        def change(draft):
            draft['off'] = sorted(set(draft.get('off', [])) - {data.vendor} | (set() if data.on else {data.vendor}))
        return self.update(data.revision, change)

    def apply(self, revision, person, *, version=None):
        with self.lock:
            draft, applied = self.draft(), self.current()
            if draft['revision'] != revision:
                raise HTTPException(409, 'The skills changed. Reload before applying.')
            changes, off = draft['changes'], draft.get('off', [])
            if version is not None:
                earlier = dict(changes={}) if version == 0 else self.read(f'v{version:08d}')
                if not earlier:
                    raise HTTPException(404, 'That version is no longer kept.')
                changes, off = earlier['changes'], earlier.get('off', [])
            if changes == applied['changes'] and off == applied.get('off', []) and version is None:
                raise HTTPException(409, 'There is nothing to apply.')
            overlay({name: {key: item[key] for key in ('vendor', 'description', 'instructions')} if item['on'] else None
                     for name, item in changes.items()})
            number = applied['version'] + 1
            record = dict(version=number, applied=int(time()), name=person, changes=changes, off=off,
                          **({'restored': version} if version is not None else {}))
            self.save(f'v{number:08d}', record)
            self.save('applied', record)
            self.save('draft', dict(revision=revision + 1, changes=changes, off=off))
            self.cached = None
            if number > KEEP_VERSIONS:
                self.rows.delete(self.partition, f'v{number - KEEP_VERSIONS:08d}')
        return dict(version=number, revision=revision + 1)

    def versions(self):
        rows = self.rows.query(f"PartitionKey eq '{self.partition}' and RowKey ge 'v' and RowKey lt 'w'")
        found = [unpack(row) for row in rows]
        return [dict({key: item[key] for key in ('version', 'applied', 'name', 'restored') if key in item},
                     changed=len(item['changes'])) for item in sorted(found, key=lambda item: -item['version'])]

    @staticmethod
    def entry(name, item, original):
        if item is None and original is None:
            return None
        base = item or original
        return dict(name=name, vendor=base['vendor'], description=base['description'], on=item['on'] if item else True,
                    built_in=original is not None, edited=bool(item and item.get('edited')), source=base.get('source'),
                    size=len(base['instructions']))

    def listing(self, *, editing):
        originals, applied = bundled(), self.current()
        draft = self.draft() if editing else None
        changes = draft['changes'] if draft else applied['changes']
        skills = []
        for name in sorted(originals.keys() | changes.keys() | (applied['changes'].keys() if draft else set())):
            item = self.entry(name, changes.get(name), originals.get(name))
            if item is None:
                item = dict(self.entry(name, applied['changes'][name], None), state='removed')
            elif draft and changes.get(name) != applied['changes'].get(name):
                item['state'] = 'new' if name not in originals and name not in applied['changes'] else 'changed'
            skills.append(item)
        off = (draft or applied).get('off', [])
        result = dict(skills=skills, vendors=VENDORS, answers={vendor: vendor not in off for vendor in PREFIXES}, version=applied['version'], applied=applied['applied'], editing=editing)
        if draft:
            result.update(revision=draft['revision'], applied_by=applied['name'],
                          pending=sum('state' in item for item in skills) + len(set(off) ^ set(applied.get('off', []))))
        return result

    def detail(self, name, *, editing):
        original, applied = bundled().get(name), self.current()['changes'].get(name)
        item = self.draft()['changes'].get(name) if editing else applied
        shown = self.entry(name, item, original) or self.entry(name, applied, None)
        if not shown:
            raise HTTPException(404, 'That skill no longer exists.')

        def text(value):
            return {key: value[key] for key in ('vendor', 'description', 'instructions')} if value else None
        return dict(shown, text=text(item or original or applied), applied=text(applied or original),
                    original=text(original))


def register(app, store):
    def reader():
        check_access()
        user = current_user.get()
        if not user:
            raise HTTPException(401, 'Microsoft sign-in required.')
        return 'manage_skills' in permissions(user)

    @app.get('/api/skills')
    def listing():
        return store.listing(editing=reader())

    @app.get('/api/skills/versions')
    def versions():
        require_action('manage_skills')
        return dict(versions=store.versions())

    @app.get('/api/skills/{name}')
    def detail(name: str):
        return store.detail(name, editing=reader())

    @app.post('/api/skills/apply')
    def apply(data: Revision):
        user = require_action('manage_skills')
        return store.apply(data.revision, user.name)

    @app.post('/api/skills/vendor')
    def switch(data: VendorSwitch):
        require_action('manage_skills')
        return dict(revision=store.switch(data))

    @app.post('/api/skills/discard')
    def discard(data: Revision):
        require_action('manage_skills')
        return dict(revision=store.discard(data.revision))

    @app.post('/api/skills/import', status_code=201)
    async def add(data: SkillImport):
        require_action('manage_skills')
        return await store.add(data)

    @app.post('/api/skills/versions/{version}/restore')
    def restore(version: int, data: Revision):
        user = require_action('manage_skills')
        return store.apply(data.revision, user.name, version=version)

    @app.put('/api/skills/{name}')
    def edit(name: str, data: SkillEdit):
        require_action('manage_skills')
        return dict(revision=store.edit(name, data))
