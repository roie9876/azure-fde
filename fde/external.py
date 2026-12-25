"""Manually synchronized, operator-approved external snapshots for enterprise FDE."""

import hashlib
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import PurePosixPath
from time import time
from typing import Annotated, Literal
from urllib.parse import parse_qsl, quote, unquote, urlsplit
from uuid import UUID

import httpx
import jwt
from azure.identity import OnBehalfOfCredential
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from . import ingestion
from .identity import current_user
from .indexing import identifier
from .ingestion import IngestionError


GRAPH = 'https://graph.microsoft.com/v1.0'
GITHUB = 'https://api.github.com'
ROOT_QUERY = '''query Root($owner: String!, $name: String!, $ref: String!) {
    repository(owner: $owner, name: $name, followRenames: false) {
        databaseId
        ref(qualifiedName: $ref) { target { __typename oid ... on Commit { tree { __typename oid } } } }
    }
}'''
FOLDER_QUERY = '''query Folder($owner: String!, $name: String!, $ref: String!, $expression: String!) {
    repository(owner: $owner, name: $name, followRenames: false) {
        databaseId
        ref(qualifiedName: $ref) { target { __typename oid } }
        object(expression: $expression) { __typename oid }
    }
}'''
EXCHANGE = 'api://AzureADTokenExchange/.default'
SESSION = ContextVar('fde_external_reader', default=None)
MAX_ITEMS = 100
MAX_DRIVE_PAGES = 8
MAX_REPO_FILES = 500
MAX_REPO_BYTES = 128 * 1024 * 1024
DriveHost = Annotated[str, Field(pattern=r'^[a-z0-9-]+\.sharepoint\.com$')]
DriveId = Annotated[str, Field(pattern=r'^[\w!-]{1,200}$')]
SiteUrl = Annotated[str, Field(max_length=280, pattern=r'^https://[a-z0-9-]+\.sharepoint\.com/(sites|teams)/[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}/?$')]
REPO_TYPES = {
    'Code': 'py js ts jsx tsx mjs cjs cs fs vb java kt kts go rs rb php c h cpp hpp cc swift scala lua dart vue svelte sql',
    'Scripts': 'sh bash zsh ps1 psm1 psd1 cmd bat',
    'Infrastructure': 'bicep bicepparam tf hcl yaml yml json jsonc xml csproj fsproj vbproj props targets toml ini conf dockerfile',
    'Documentation': 'md mdx txt rst adoc html htm jsonl',
}
REPO_NAMES = ('dockerfile', 'containerfile', 'makefile', 'license', 'readme', 'cmakelists.txt')
TEXT = {'.'+extension for extensions in REPO_TYPES.values() for extension in extensions.split()}
UNSAFE_PATH = re.compile(r'(?:^|[/._-])(?:secrets?|credentials?|passwords?|tokens?|state|tfstate|env|keys?|private[_-]?keys?|id_rsa|id_ed25519|tfvars)(?:[/._-]|$)|(?:^|/)private(?:/|\.|$)', re.I)
BUILD_PATH = re.compile(r'(?:^|/)(?:node_modules|vendor|dist|build|bin|obj|target|coverage|__pycache__|venv|out)/|(?:^|/)(?:package-lock|composer\.lock|yarn\.lock|pnpm-lock)\b|\.(?:min|generated|g)\.(?:js|ts|cs)$', re.I)


def repository_file(path):
    name = PurePosixPath(path)
    return (not UNSAFE_PATH.search(path) and not BUILD_PATH.search(path)
            and not any(part.startswith('.') for part in path.split('/'))
            and (name.suffix.lower() in TEXT or name.name.lower() in REPO_NAMES
                 or name.suffix.lower() in ingestion.IMAGES or name.suffix.lower() == '.drawio'))


UNSAFE_TEXT = re.compile(r'(?i)-----BEGIN [^\n]*KEY|\b(?:password|clientsecret|secret|token|accountkey|api[_-]?key)\s*[:=]|'
                         r'\bbearer\s+\S+|[?&]sig=|\b(?:gh[pousr]_|github_pat_|AKIA)[A-Za-z0-9_]{12,}')


def repository_policy():
    return dict(types={**REPO_TYPES, 'Diagrams':'drawio', 'Images':' '.join(ext[1:] for ext in ingestion.IMAGES)},
                names=REPO_NAMES, sensitive=UNSAFE_PATH.pattern, generated=BUILD_PATH.pattern,
                restricted=UNSAFE_TEXT.pattern.removeprefix('(?i)'), files=MAX_REPO_FILES, total=MAX_REPO_BYTES)


class Location(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: str = Field(pattern=r'^[a-z][a-z0-9-]{1,47}$')
    title: str = Field(min_length=1, max_length=96)
    publisher: str
    approval: str = Field(pattern=r'^[a-zA-Z0-9_-]{8,80}$')
    synthetic: Literal[True]

    @model_validator(mode='after')
    def check_publisher(self):
        if self.name == 'folder-upload' or not self.title.strip() or not self.title.isprintable():
            raise ValueError('Expected a distinct external location and title.')
        if str(UUID(self.publisher)) != self.publisher or not UUID(self.publisher).int:
            raise ValueError('Pin the approved publisher by Entra object ID.')
        return self


class SelectedLibrary(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    site_url: SiteUrl
    web: str
    name: str = Field(min_length=1, max_length=255)


class DriveLocation(Location):
    provider: Literal['sharepoint', 'onedrive']
    site: str
    drive: DriveId
    folder: DriveId
    parent: DriveId
    download_host: DriveHost
    permission: Literal['Sites.Selected', 'Files.SelectedOperations.Selected']
    conditional_access_reviewed: Literal[True]
    uniform_access: Literal[True]
    unlabelled: Literal[True]
    library: SelectedLibrary | None = None

    @model_validator(mode='after')
    def check_scope(self):
        if (not UUID(self.site).int or self.folder == self.parent
                or (self.provider == 'onedrive') != (self.permission == 'Files.SelectedOperations.Selected')):
            raise ValueError('Expected a reviewed site grant or a personal OneDrive folder grant.')
        if self.library and (self.provider != 'sharepoint' or urlsplit(self.library.site_url).netloc != self.download_host
                or not UUID(self.library.web).int or str(UUID(self.library.web)) != self.library.web
                or not self.library.name.isprintable() or not self.library.name.strip()):
            raise ValueError('Expected an approved SharePoint site, web and library.')
        return self


def repository_part(value):
    if UNSAFE_PATH.search(value) or any(not part or part.startswith('.') or '..' in part for part in value.split('/')):
        raise ValueError('Pin the repository, branch and folder.')
    return value


RepositoryName = Annotated[str, Field(pattern=r'^[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+$'), AfterValidator(repository_part)]
RepositoryBranch = Annotated[str, Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_./-]{0,180}$'), AfterValidator(repository_part)]
RepositoryFolder = Annotated[str, Field(pattern=r'^[a-zA-Z0-9][a-zA-Z0-9_./-]{0,240}$'), AfterValidator(repository_part)]


class RepositoryLocation(Location):
    provider: Literal['github']
    repository: RepositoryName
    repository_id: int = Field(gt=0)
    installation: int = Field(gt=0)
    branch: RepositoryBranch
    folder: RepositoryFolder | Literal['/']
    readers: dict[str, int] = Field(min_length=1)

    @model_validator(mode='after')
    def check_scope(self):
        for principal, number in self.readers.items():
            if str(UUID(principal)) != principal or not UUID(principal).int or number <= 0:
                raise ValueError('Expected an Entra object ID to GitHub user ID mapping.')
        if self.publisher not in self.readers or len(set(self.readers.values())) != len(self.readers):
            raise ValueError('Require distinct approved user mappings including the publisher.')
        return self

    def permalink(self, origin, location):
        path = origin['path']
        commit = origin['commit']
        if not re.fullmatch('[a-f0-9]{40}', commit) or (self.folder != '/' and not path.startswith(self.folder+'/')):
            raise IngestionError('unverified_reference')
        for segment in path.split('/'):
            validate_name(segment)
        url = f'https://github.com/{self.repository}/blob/{commit}/{quote(path, safe="/")}'
        suffix = PurePosixPath(path).suffix.lower()
        if suffix in ingestion.IMAGES or suffix == '.drawio':
            return url
        match = re.fullmatch(r'([a-f0-9]{40}) (L[1-9][0-9]*-L[1-9][0-9]*) \(declared, not deployed\)', location)
        if not match or match[1] != commit:
            raise IngestionError('unverified_reference')
        return url+'#'+match[2]


class ConnectorTrust(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    sharepoint_host: DriveHost | None = None
    onedrive_host: DriveHost | None = None
    github_installation: int | None = Field(default=None, gt=0)
    github_users: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode='after')
    def validate_mappings(self):
        if bool(self.github_installation) != bool(self.github_users) or len(set(self.github_users.values())) != len(self.github_users):
            raise ValueError('Pin the GitHub installation and distinct verified reader identities together.')
        for principal, number in self.github_users.items():
            if str(UUID(principal)) != principal or not UUID(principal).int or number <= 0:
                raise ValueError('Invalid GitHub identity mapping.')
        return self

    def allows(self, location):
        if isinstance(location, RepositoryLocation):
            return (self.github_installation == location.installation
                    and location.readers.items() <= self.github_users.items())
        host = self.sharepoint_host if location.provider == 'sharepoint' else self.onedrive_host
        return host is not None and location.download_host == host


class RegisterLocation(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    revision: int = Field(ge=0)
    location: DriveLocation | RepositoryLocation
    reviewed: bool
    request_snapshot: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')


class SiteLookup(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    url: SiteUrl
    reviewed: bool


class DriveLookup(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    provider: Literal['sharepoint', 'onedrive']
    drive: DriveId | None = None
    path: str = Field(min_length=1, max_length=400)
    reviewed: bool
    site_url: SiteUrl | None = None
    library_snapshot: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')

    @model_validator(mode='after')
    def check_path(self):
        if self.provider == 'sharepoint' and not self.drive:
            raise ValueError('Select a SharePoint library.')
        if (bool(self.site_url) != bool(self.library_snapshot) or self.site_url and self.provider != 'sharepoint'):
            raise ValueError('Use a checked site and library together for SharePoint only.')
        for part in self.path.split('/'):
            if (not part or part.startswith(('.', '~', ' ')) or part.endswith((' ', '.')) or len(part) > 255
                    or not part.isprintable() or re.search(r'[\\*<>?:|#%"]', part)):
                raise ValueError('Use an exact drive-relative folder path.')
        return self


class RepositoryLookup(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    provider: Literal['github']
    repository: RepositoryName = Field(max_length=141)
    branch: RepositoryBranch | None = None
    folder: RepositoryFolder | Literal['/']
    reviewed: bool

    @field_validator('repository', mode='before')
    @classmethod
    def repository_url(cls, value):
        if isinstance(value, str) and value.startswith('https://github.com/'):
            return value.removeprefix('https://github.com/').removesuffix('/').removesuffix('.git')
        return value


class SnapshotFile(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    path: str = Field(min_length=1, max_length=1024)
    size: int = Field(gt=0, le=ingestion.MAX_UPLOAD_BYTES)
    digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    blob: str = Field(pattern=r'^[0-9a-f]{40}$')
    original_blob: str | None = Field(default=None, pattern=r'^[0-9a-f]{40}$')


class PersonalRepository(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    repository: RepositoryName = Field(max_length=141)
    branch: RepositoryBranch
    folder: RepositoryFolder | Literal['/']
    commit: str = Field(pattern=r'^[0-9a-f]{40}$')
    files: list[SnapshotFile] = Field(min_length=1, max_length=MAX_REPO_FILES)
    synthetic: Literal[True]
    reviewed: Literal[True]

    @model_validator(mode='after')
    def validate_files(self):
        try:
            ExternalSources.check_items([item.model_dump() for item in self.files], repository=True)
            for item in self.files:
                if (self.folder != '/' and not item.path.startswith(self.folder+'/')) or not repository_file(item.path):
                    raise ValueError('invalid_repository_path')
                for part in item.path.split('/'):
                    if part.startswith('.') or validate_name(part) != part:
                        raise ValueError('invalid_repository_path')
        except IngestionError:
            raise ValueError('invalid_repository_manifest') from None
        return self


def check_repository_file(path, data, expected):
    blob = hashlib.sha1(f'blob {len(data)}\0'.encode('ascii'))
    blob.update(data)
    if blob.hexdigest() != expected:
        raise IngestionError('content_mismatch')
    if PurePosixPath(path).suffix.lower() in ingestion.IMAGES:
        ingestion.check_signature(ingestion.validate_input(path, data), data)
        return
    try:
        if b'\0' in data or not data.strip() or UNSAFE_TEXT.search(data.decode('utf-8')):
            raise IngestionError('restricted_repository_content')
    except UnicodeDecodeError:
        raise IngestionError('restricted_repository_content') from None


LocationLookup = Annotated[DriveLookup | RepositoryLookup, Field(discriminator='provider')]


class LocationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    lookup: LocationLookup
    title: str = Field(min_length=1, max_length=96)
    snapshot: str = Field(pattern=r'^[a-f0-9]{64}$')
    reviewed: bool


class DismissLocation(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    snapshot: str = Field(pattern=r'^[a-f0-9]{64}$')
    reviewed: bool


def approved_locations(raw):
    entries = TypeAdapter(list[DriveLocation | RepositoryLocation]).validate_json(raw)
    locations = {entry.name: entry for entry in entries}
    if len(locations) != len(entries) or 'folder-upload' in locations:
        raise ValueError('Use unique, approved external locations.')
    return locations


def checked_json(response, *, paged=False):
    if response.status_code not in (200, 201) or len(response.content) > 4*1024*1024:
        raise IngestionError('source_unavailable')
    result = response.json()
    if (not isinstance(result, dict) or result.get('error') or result.get('truncated')
            or not paged and '@odata.nextLink' in result):
        raise IngestionError('incomplete_source')
    return result


def bounded_bytes(client, url, size, headers=None):
    with client.stream('GET', url, headers=headers, follow_redirects=False) as response:
        if response.status_code != 200:
            raise IngestionError('source_unavailable')
        output = bytearray()
        for part in response.iter_bytes(65536):
            if len(output)+len(part) > size:
                raise IngestionError('content_mismatch')
            output.extend(part)
        if len(output) != size:
            raise IngestionError('content_mismatch')
        return bytes(output)


def validate_name(name):
    if (not name or name.startswith('.') or name.endswith((' ', '.')) or len(name) > 255
            or '/' in name or '\\' in name or ':' in name or not name.isprintable()):
        raise IngestionError('invalid_path')
    return name


class ExternalSources:
    def __init__(self, auth, locations, *, identity=None, client=None, github_assertion=None, trust=None):
        self.auth = auth
        self.approved = locations
        self.identity, self.client, self.github_assertion = identity, client, github_assertion
        self.trust = trust or ConnectorTrust()

    def scoped(self, entries):
        approved = self.approved.copy()
        for name, raw in entries.items():
            location = TypeAdapter(DriveLocation | RepositoryLocation).validate_python(raw)
            if name != location.name or name in approved:
                raise IngestionError('invalid_location_registry')
            if self.trust.allows(location):
                approved[name] = location
        return ExternalSources(self.auth, approved, identity=self.identity, client=self.client,
                               github_assertion=self.github_assertion, trust=self.trust)

    @contextmanager
    def bind(self, assertion):
        user = current_user.get()
        bound = SESSION.set(dict(owner=user.owner, assertion=assertion))
        try:
            yield
        finally:
            SESSION.reset(bound)

    def for_turn(self, context, user):
        session = SESSION.get()
        if session and session['owner'] == user.owner and session.get('graph'):
            context.run(SESSION.set, dict(owner=user.owner, graph=session['graph']))

    def locations(self, provider, owner):
        return {key: (f'{item.title}: {item.repository} / {item.branch} / {item.folder}'
                  if isinstance(item, RepositoryLocation) else item.title)
            for key, item in self.approved.items() if item.provider == provider
                and owner == f'{self.auth.tenant}:{self.auth.audience}:{item.publisher}'}

    def binding(self, provider, key, owner):
        if key not in self.locations(provider, owner):
            raise IngestionError('unapproved_source')
        return identifier(self.auth.tenant, self.auth.audience, self.approved[key].model_dump(exclude_none=True))

    def target(self, key):
        location = self.approved[key]
        fields = {'approval', 'folder', 'site', 'drive', 'parent', 'permission', 'download_host', 'library',
                  'installation', 'repository', 'repository_id', 'branch'}
        result = location.model_dump(include=fields, exclude_none=True)
        if isinstance(location, RepositoryLocation):
            result['reader_count'] = len(location.readers)
        return result

    def graph_token(self, user):
        session = SESSION.get()
        if not session or user.owner != session['owner'] or user.expires <= time():
            raise IngestionError('source_access_required')
        if 'graph' not in session:
            with OnBehalfOfCredential(tenant_id=self.auth.tenant, client_id=self.auth.audience,
                    user_assertion=session['assertion'], client_assertion_func=lambda: self.identity.get_token(EXCHANGE).token) as delegated:
                session['graph'] = delegated.get_token('https://graph.microsoft.com/.default')
        token = session['graph']
        if min(token.expires_on, user.expires) <= time():
            raise IngestionError('source_access_required')
        return token

    def graph_headers(self, user):
        return {'Authorization': 'Bearer '+self.graph_token(user).token}

    def drive_children(self, endpoint, user, fields, expected_count):
        params = {**fields, '$top': str(MAX_ITEMS)}
        response = self.client.get(endpoint, headers=self.graph_headers(user), params=params, follow_redirects=False)
        seen = set()
        count = 0
        while True:
            page = checked_json(response, paged=True)
            if not isinstance(page.get('value'), list) or count+len(page['value']) > MAX_ITEMS:
                raise IngestionError('incomplete_source')
            count += len(page['value'])
            yield from page['value']
            if '@odata.nextLink' not in page:
                if expected_count is not None and (type(expected_count) is not int or expected_count != count):
                    raise IngestionError('incomplete_source')
                return
            link = page['@odata.nextLink']
            if (not isinstance(link, str) or len(link) > 8192 or not link.isascii() or not link.isprintable()
                    or link.partition('?')[0] != endpoint or '#' in link or link in seen or len(seen)+1 >= MAX_DRIVE_PAGES):
                raise IngestionError('incomplete_source')
            try:
                query = parse_qsl(urlsplit(link).query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
            except ValueError:
                raise IngestionError('incomplete_source') from None
            options = {key.lower():value for key, value in query}
            if (len(options) != len(query) or not options.pop('$skiptoken', '') or not options.items() <= params.items()):
                raise IngestionError('incomplete_source')
            seen.add(link)
            response = self.client.get(link, headers=self.graph_headers(user), follow_redirects=False)

    def personal_drive(self, user):
        response = self.client.get(GRAPH+'/me/drives', headers=self.graph_headers(user),
                                   params={'$select':'id,driveType,owner,webUrl', '$top':'1'}, follow_redirects=False)
        choices = checked_json(response).get('value')
        if not isinstance(choices, list) or len(choices) != 1:
            raise IngestionError('source_access_required')
        drive, = choices
        try:
            drive_id = TypeAdapter(DriveId).validate_python(drive['id'])
            address = urlsplit(drive['webUrl'])
            owner = drive['owner']['user']['id']
        except (KeyError, ValueError, TypeError, AttributeError):
            raise IngestionError('source_access_required') from None
        if (drive.get('driveType') != 'business' or owner != user.owner.split(':')[-1]
                or address.scheme != 'https' or address.netloc.lower() != self.trust.onedrive_host
                or address.query or address.fragment or not address.path.startswith('/personal/')):
            raise IngestionError('source_access_required')
        return drive_id

    def drive_endpoint(self, provider, drive_id, user, *, library=None):
        endpoint = f'{GRAPH}/drives/{drive_id}'
        fields = 'id,driveType,owner' if provider == 'onedrive' else 'id,driveType,name' if library else 'id,driveType'
        drive = checked_json(self.client.get(endpoint, headers=self.graph_headers(user),
                                             params={'$select':fields}, follow_redirects=False))
        personal = provider == 'onedrive'
        owner = ((drive.get('owner') or {}).get('user') or {}).get('id')
        if (drive.get('id') != drive_id or drive.get('driveType') != ('business' if personal else 'documentLibrary')
                or personal and owner != user.owner.split(':')[-1] or library and drive.get('name') != library):
            raise IngestionError('source_access_required')
        return endpoint

    def within_site(self, item, location, root=None):
        ids = item.get('sharepointIds')
        if (not isinstance(ids, dict) or str(ids.get('siteId')).lower() != location.site.lower()
                or 'tenantId' in ids and str(ids['tenantId']).lower() != self.auth.tenant):
            return False
        if location.library and (str(ids.get('webId')).lower() != location.library.web or 'tenantId' not in ids
                or ids.get('siteUrl') not in (location.library.site_url, location.library.site_url+'/')):
            return False
        try:
            if 'siteUrl' in ids:
                address = urlsplit(ids['siteUrl'])
                if (address.scheme != 'https' or address.netloc.lower() != location.download_host
                        or address.query or address.fragment):
                    return False
            for name in ('webId', 'listId'):
                if name in ids or root is not None and name in root:
                    value = UUID(ids[name])
                    if not value.int or root is not None and value != UUID(root[name]):
                        return False
        except (KeyError, ValueError, TypeError, AttributeError):
            return False
        return True

    def site_libraries(self, request, user):
        host = self.trust.sharepoint_host
        url = request.url.removesuffix('/')
        address = urlsplit(url)
        if (not request.reviewed or not host or address.netloc != host
                or not user.owner.startswith(f'{self.auth.tenant}:{self.auth.audience}:')):
            raise IngestionError('source_access_required')
        site = checked_json(self.client.get(f'{GRAPH}/sites/{host}:{address.path}', headers=self.graph_headers(user),
                                            params={'$select':'id,webUrl,isPersonalSite'}, follow_redirects=False))
        try:
            domain, collection, web = site['id'].split(',')
            collection, web = UUID(collection), UUID(web)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise IngestionError('unsupported_source_item') from None
        if (domain.lower() != host or not collection.int or not web.int or site.get('isPersonalSite') is not False
                or site.get('webUrl') not in (url, url+'/')):
            raise IngestionError('source_moved')
        endpoint = f'{GRAPH}/sites/{host},{collection},{web}/drives'
        fields = {'$select':'id,name,driveType,webUrl,sharepointIds'}
        choices, drives, names = [], set(), set()
        for item in self.drive_children(endpoint, user, fields, None):
            try:
                drive = TypeAdapter(DriveId).validate_python(item['id'])
                name = validate_name(item['name'])
                link = item['webUrl']
                folder = unquote(link.removeprefix(url+'/').removesuffix('/'), errors='strict')
                validate_name(folder)
            except (KeyError, TypeError, ValueError, AttributeError):
                raise IngestionError('unsupported_source_item') from None
            if (item.get('driveType') != 'documentLibrary' or 'system' in item or not link.startswith(url+'/')
                    or '?' in link or '#' in link or drive in drives or name.casefold() in names):
                raise IngestionError('unsupported_source_item')
            ids = item.get('sharepointIds', {})
            for field, expected in [('tenantId', self.auth.tenant), ('siteId', str(collection)), ('webId', str(web))]:
                if not isinstance(ids, dict) or field in ids and str(ids[field]).lower() != expected:
                    raise IngestionError('source_moved')
            drives.add(drive)
            names.add(name.casefold())
            snapshot = identifier(user.owner, url, str(collection), str(web), drive, name, link)
            choices.append(dict(drive=drive, name=name, snapshot=snapshot))
        self.graph_token(user)
        return dict(site=str(collection), web=str(web), libraries=sorted(choices, key=lambda item:item['name'].casefold()))

    def lookup_drive(self, request, user):
        host = self.trust.onedrive_host if request.provider == 'onedrive' else self.trust.sharepoint_host
        if not request.reviewed or not host or not user.owner.startswith(f'{self.auth.tenant}:{self.auth.audience}:'):
            raise IngestionError('source_access_required')
        selected = None
        if request.site_url:
            report = self.site_libraries(SiteLookup(url=request.site_url, reviewed=True), user)
            selected = next((item for item in report['libraries'] if item['drive'] == request.drive
                             and item['snapshot'] == request.library_snapshot), None)
            if not selected:
                raise IngestionError('source_changed')
        drive_id = request.drive
        if request.provider == 'onedrive' and not drive_id:
            drive_id = self.personal_drive(user)
        endpoint = self.drive_endpoint(request.provider, drive_id, user, library=selected['name'] if selected else None)
        path = '/'.join(quote(part, safe='') for part in request.path.split('/'))
        fields = 'id,name,folder,file,parentReference,sharepointIds,remoteItem,deleted,malware,package'
        item = checked_json(self.client.get(endpoint+'/root:/'+path, headers=self.graph_headers(user),
                                            params={'$select':fields}, follow_redirects=False))
        ids = item.get('sharepointIds') or {}
        parent = item.get('parentReference') or {}
        try:
            site = UUID(ids['siteId'])
            address = urlsplit(ids['siteUrl'])
            folder_id = TypeAdapter(DriveId).validate_python(item['id'])
            parent_id = TypeAdapter(DriveId).validate_python(parent['id'])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise IngestionError('unsupported_source_item') from None
        if (not site.int or address.scheme != 'https' or address.netloc.lower() != host or address.query or address.fragment
                or str(ids.get('tenantId')).lower() != self.auth.tenant or not isinstance(item.get('folder'), dict)
                or parent.get('driveId') != drive_id or folder_id == parent_id or user.expires <= time()
                or item.get('name') != request.path.split('/')[-1]
                or any(flag in item for flag in ('file', 'remoteItem', 'deleted', 'malware', 'package'))):
            raise IngestionError('unsupported_source_item')
        target = dict(site=str(site), drive=drive_id, parent=parent_id, folder=folder_id)
        if selected:
            if (str(site) != report['site'] or str(ids.get('webId')).lower() != report['web']
                    or ids['siteUrl'].removesuffix('/') != request.site_url.removesuffix('/')):
                raise IngestionError('source_moved')
            target['library'] = dict(site_url=request.site_url.removesuffix('/'), web=report['web'], name=selected['name'])
        return target

    def drive_items(self, location, user, download, expected=None, *, authorize=None):
        if location.provider == 'onedrive' and location.publisher != user.owner.split(':')[-1]:
            raise IngestionError('source_access_required')
        library = location.library.name if location.library else None
        base = self.drive_endpoint(location.provider, location.drive, user, library=library)+'/items/'
        fields = {'$select': 'id,name,eTag,size,file,folder,parentReference,remoteItem,deleted,malware,package,sharepointIds'}
        root = checked_json(self.client.get(base+location.folder, headers=self.graph_headers(user), params=fields, follow_redirects=False))
        if (root.get('id') != location.folder or not isinstance(root.get('folder'), dict) or not self.within_site(root, location)
                or any(flag in root for flag in ('file', 'remoteItem', 'deleted', 'malware', 'package'))
                or root['parentReference'].get('id') != location.parent or root['parentReference'].get('driveId') != location.drive):
            raise IngestionError('source_moved')
        result, parents, seen = [], [(location.folder, location.name, root['folder'].get('childCount'))], {location.folder}
        while parents:
            parent, path, count = parents.pop()
            for item in self.drive_children(base+parent+'/children', user, fields, count):
                key = item['id']
                if (not re.fullmatch(r'[\w!-]{1,200}', key) or key in seen or len(seen) > MAX_ITEMS
                        or not self.within_site(item, location, root['sharepointIds']) or ('file' in item and 'folder' in item)
                        or item['parentReference'].get('driveId') != location.drive or item['parentReference'].get('id') != parent
                        or any(flag in item for flag in ('remoteItem', 'deleted', 'malware', 'package'))):
                    raise IngestionError('unsupported_source_item')
                seen.add(key)
                relative = path+'/'+validate_name(item['name'])
                if 'folder' in item:
                    if not isinstance(item['folder'], dict):
                        raise IngestionError('unsupported_source_item')
                    parents.append((key, relative, item['folder'].get('childCount')))
                    continue
                etag = item.get('eTag')
                if (not isinstance(item.get('file'), dict) or not isinstance(etag, str) or etag in ('', '*')
                        or not etag.isascii() or not etag.isprintable() or etag.strip() != etag):
                    raise IngestionError('unsupported_source_item')
                ingestion.validate_path(relative, item['size'])
                result.append(dict(id=key, path=relative, size=item['size'], etag=etag))
        self.check_items(result, expected)
        for item in result:
            token = self.graph_token(user)
            proof = {'Authorization':'Bearer '+token.token, 'If-Match':item['etag']}
            with self.client.stream('GET', base+item['id']+'/content', headers=proof, follow_redirects=False) as response:
                url = response.headers.get('location', '')
                address = urlsplit(url)
                if (response.status_code != 302 or len(response.headers.get_list('location')) != 1
                        or address.scheme != 'https' or address.netloc.lower() != location.download_host or address.fragment):
                    raise IngestionError('source_access_required')
            if min(user.expires, token.expires_on) <= time():
                raise IngestionError('source_access_required')
            if download:
                if authorize:
                    authorize()
                    self.graph_token(user)
                item['data'] = bounded_bytes(self.client, url, item['size'])
                if min(user.expires, token.expires_on) <= time():
                    raise IngestionError('source_access_required')
        return result

    @staticmethod
    def check_items(items, expected=None, *, repository=False):
        count = MAX_REPO_FILES if repository else ingestion.MAX_FOLDER_FILES
        total = MAX_REPO_BYTES if repository else ingestion.MAX_FOLDER_BYTES
        if (len(items) > count or any(not 0 < item['size'] <= ingestion.MAX_UPLOAD_BYTES
                or len(item['path']) > 1024 for item in items) or sum(item['size'] for item in items) > total
                or len({item['path'].casefold() for item in items}) != len(items)):
            raise IngestionError('invalid_source_manifest')
        items.sort(key=lambda item: item['path'])
        if expected is not None and items != expected:
            raise IngestionError('source_changed')

    def github_access(self, repository, installation_id, number, user, *, repository_id=None):
        if (not number or not installation_id or not self.github_assertion or user.expires <= time()
                or not user.owner.startswith(f'{self.auth.tenant}:{self.auth.audience}:')):
            raise IngestionError('source_access_required')
        repo = f'{GITHUB}/repos/{repository}'
        app = {'Authorization': 'Bearer '+self.github_assertion(), 'Accept': 'application/vnd.github+json'}
        settings = dict(permissions={'contents': 'read', 'metadata': 'read'})
        if repository_id is None:
            settings['repositories'] = [repository.split('/')[1]]
        else:
            settings['repository_ids'] = [repository_id]
        installation = checked_json(self.client.get(repo+'/installation', headers=app, follow_redirects=False))
        owner = (installation.get('account') or {}).get('login', '')
        if (installation.get('id') != installation_id or str(installation.get('app_id')) != os.getenv('FDE_GITHUB_APP_ID')
                or owner.lower() != repository.split('/')[0].lower() or installation.get('repository_selection') != 'selected'
                or installation.get('permissions') != settings['permissions'] or installation.get('suspended_at', '') is not None
                or installation.get('suspended_by') is not None or user.expires <= time()):
            raise IngestionError('unexpected_repository_grant')
        issued = checked_json(self.client.post(f'{GITHUB}/app/installations/{installation_id}/access_tokens',
                              headers=app, json=settings, follow_redirects=False))
        repos = issued.get('repositories')
        if (issued.get('permissions') != settings['permissions'] or issued.get('repository_selection', 'selected') != 'selected'
                or not isinstance(repos, list) or len(repos) != 1 or type(repos[0].get('id')) is not int or repos[0]['id'] <= 0
                or repository_id is not None and repos[0]['id'] != repository_id
                or repository_id is None and repos[0].get('full_name', '').lower() != repository.lower()):
            raise IngestionError('unexpected_repository_grant')
        headers = {'Authorization': 'Bearer '+issued['token'], 'Accept': 'application/vnd.github+json'}
        login = checked_json(self.client.get(f'{GITHUB}/user/{number}', headers=headers, follow_redirects=False))['login']
        permission = checked_json(self.client.get(f'{repo}/collaborators/{quote(login, safe="")}/permission',
                                                  headers=headers, follow_redirects=False))
        if permission['user']['id'] != number or permission['permission'] not in ('read', 'write', 'admin') or user.expires <= time():
            raise IngestionError('source_access_required')
        return headers, repos[0]['id']

    def github_head(self, location, headers, repository_id):
        repo = f'{GITHUB}/repos/{location.repository}'
        metadata = checked_json(self.client.get(repo, headers=headers, follow_redirects=False))
        if metadata['id'] != repository_id:
            raise IngestionError('repository_changed')
        if location.branch is None:
            default = TypeAdapter(RepositoryBranch).validate_python(metadata.get('default_branch'), strict=True)
            location = location.model_copy(update={'branch':default})
        branch = checked_json(self.client.get(repo+'/git/ref/heads/'+quote(location.branch, safe='/'), headers=headers, follow_redirects=False))
        target = branch.get('object') or {}
        commit = target.get('sha', '')
        if (branch.get('ref') != 'refs/heads/'+location.branch or target.get('type') != 'commit'
                or not re.fullmatch('[a-f0-9]{40}', commit)):
            raise IngestionError('invalid_commit')
        return location, commit

    def github_folder(self, location, user, headers, repository_id, commit):
        if user.expires <= time():
            raise IngestionError('source_access_required')
        owner, name = location.repository.split('/')
        root = location.folder == '/'
        variables = dict(owner=owner, name=name, ref='refs/heads/'+location.branch)
        if not root:
            variables['expression'] = commit+':'+location.folder
        response = self.client.post(GITHUB+'/graphql', headers={**headers, 'Accept':'application/json'},
                                    json=dict(query=ROOT_QUERY if root else FOLDER_QUERY, variables=variables), follow_redirects=False)
        result = checked_json(response)
        data = result.get('data')
        repository = data.get('repository') if isinstance(data, dict) else None
        if (response.status_code != 200 or 'errors' in result or not isinstance(repository, dict)
                or type(repository.get('databaseId')) is not int or repository['databaseId'] != repository_id):
            raise IngestionError('invalid_tree')
        reference = repository.get('ref')
        target = reference.get('target') if isinstance(reference, dict) else None
        if not isinstance(target, dict) or target.get('__typename') != 'Commit' or target.get('oid') != commit:
            raise IngestionError('source_changed')
        folder = target.get('tree') if root else repository.get('object')
        if (not isinstance(folder, dict) or folder.get('__typename') != 'Tree' or not isinstance(folder.get('oid'), str)
                or not re.fullmatch('[a-f0-9]{40}', folder['oid'])):
            raise IngestionError('invalid_tree')
        if user.expires <= time():
            raise IngestionError('source_access_required')
        return folder['oid']

    def lookup_repository(self, request, user):
        if not request.reviewed:
            raise IngestionError('source_access_required')
        number = self.trust.github_users.get(user.owner.split(':')[-1])
        headers, repository_id = self.github_access(request.repository, self.trust.github_installation, number, user)
        request, commit = self.github_head(request, headers, repository_id)
        tree = self.github_folder(request, user, headers, repository_id, commit)
        return dict(repository=request.repository, repository_id=repository_id, installation=self.trust.github_installation,
                    branch=request.branch, folder=request.folder, git=dict(commit=commit, tree=tree))

    def repository_items(self, location, user, download, expected=None, *, authorize=None):
        number = location.readers.get(user.owner.split(':')[-1])
        headers, repository_id = self.github_access(location.repository, location.installation, number, user,
                                                    repository_id=location.repository_id)
        repo = f'{GITHUB}/repos/{location.repository}'
        location, commit = self.github_head(location, headers, repository_id)
        if expected and any(item.get('commit') != commit for item in expected):
            raise IngestionError('source_changed')
        root = self.github_folder(location, user, headers, repository_id, commit)
        tree = checked_json(self.client.get(repo+'/git/trees/'+root, headers=headers, params={'recursive':'1'},
                                            follow_redirects=False))
        if tree.get('sha') != root or tree.get('truncated') is not False or not isinstance(tree.get('tree'), list):
            raise IngestionError('invalid_tree')
        result = []
        for item in tree['tree']:
            path = item['path']
            if item['type'] != 'blob' or item.get('mode') not in ('100644', '100755') or not repository_file(path) or not item.get('size'):
                continue
            relative = '/'.join(validate_name(part) for part in path.split('/'))
            if location.folder != '/':
                relative = location.folder + '/' + relative
            if not re.fullmatch('[a-f0-9]{40}', item['sha']):
                raise IngestionError('invalid_tree')
            result.append(dict(id=item['sha'], path=relative, size=item['size'], commit=commit))
        self.check_items(result, expected, repository=True)
        if download:
            for item in result:
                if authorize:
                    authorize()
                if user.expires <= time():
                    raise IngestionError('source_access_required')
                data = bounded_bytes(self.client, repo+'/git/blobs/'+item['id'], item['size'],
                                     {**headers, 'Accept': 'application/vnd.github.raw+json'})
                check_repository_file(item['path'], data, item['id'])
                item['data'] = data
        if user.expires <= time():
            raise IngestionError('source_access_required')
        return result

    def items(self, row, user, *, download=False, expected=None, authorize=None):
        if (not user.owner.startswith(f'{self.auth.tenant}:{self.auth.audience}:') or user.expires <= time()
                or row['binding'] != self.binding(row['provider'], row['scope'], row['owner'])):
            raise IngestionError('source_access_required')
        location = self.approved[row['scope']]
        if (download or location.provider == 'onedrive') and row['owner'] != user.owner:
            raise IngestionError('source_access_required')
        if isinstance(location, RepositoryLocation):
            return self.repository_items(location, user, download, expected, authorize=authorize)
        return self.drive_items(location, user, download, expected, authorize=authorize)

    def entitled(self, row, user):
        try:
            return row['origin'] == self.items(row, user)
        except Exception:
            return False


def github_assertion():
    issued = int(time())
    return jwt.encode(dict(iat=issued-60, exp=issued+480, iss=os.environ['FDE_GITHUB_APP_ID']),
                      os.environ['FDE_GITHUB_APP_PEM'], algorithm='RS256')