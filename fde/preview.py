"""Opt-in loopback-only rehearsal with disposable data, not an Entra installation."""

import argparse
import asyncio
import hashlib
import io
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from uuid import uuid4

import pypdf
import uvicorn
from fastapi import HTTPException, Response

from .enterprise import _gateway, sample_pdf
from .history import History, LocalRows
from .identity import EnterpriseEntra, User, check_access, current_user, require_action
from .ingestion import FileAnalysis, IngestionError, clamav_scanner, screen_file, validate_input
from .skill_store import SkillStore
from .onboarding import Authorization, ConnectorPolicy, SourceCommand, SourceEdit, UPLOAD


EXAMPLES = {
    'Platform standard': b'Workload,Rule,Days\nAzure Backup,Retain daily recovery points for 35 days,35\n',
    'Archive exception': b'Workload,Rule,Days\nAzure Backup,Retain daily recovery points for 90 days,90\n',
}


SAMPLE_PDF = sample_pdf()


class PreviewUsers:
    host = None

    def __init__(self):
        self.tenant, self.audience, self.client = (str(uuid4()) for _ in range(3))
        self.groups = {key: str(uuid4()) for key in ('platform', 'operations')}
        self.people = {}
        for name, role in [('admin', EnterpriseEntra.ADMIN), ('manager', EnterpriseEntra.MANAGER),
                           ('member', EnterpriseEntra.USER), ('outside', EnterpriseEntra.USER)]:
            groups = frozenset({self.groups['platform']}) if name == 'member' else frozenset()
            self.people[name] = User(f'{self.tenant}:{self.audience}:{uuid4()}', frozenset({role}), int(time()) + 86400, groups,
                                     f'Preview {name}')

    def verify(self, header):
        scheme, _, profile = header.partition(' ')
        if scheme != 'Preview' or profile not in self.people:
            raise HTTPException(401, 'Choose a preview identity.')
        return self.people[profile]


async def fixture_scan(data):
    if data != SAMPLE_PDF and data not in EXAMPLES.values():
        raise ValueError('No scanner available for user files.')
    return True


async def offline_fetch(repository, commit, path):
    raise HTTPException(422, 'GitHub import is not available in the local preview.')


class PreviewPdfAnalyzer:
    def __init__(self, tenant, scan):
        self.tenant = tenant
        self.scan = scan

    async def analyze(self, path, data, *, image_kind='document'):
        if validate_input(path, data) != '.pdf':
            raise IngestionError('analyzer_unavailable')
        _, pages = await screen_file(path, data, self.scan, image_kind=image_kind)
        if pages > 100:
            raise IngestionError('pdf_too_large')
        try:
            return await asyncio.to_thread(self._extract, path, data, pages)
        except IngestionError:
            raise
        except Exception:
            raise IngestionError('pdf_invalid') from None

    def _extract(self, path, data, pages):
        document = pypdf.PdfReader(io.BytesIO(data), strict=True)
        contents = []
        remaining = 1_000_000
        for number, page in enumerate(document.pages, 1):
            text = page.extract_text().strip()
            if not text or '\x00' in text:
                raise IngestionError('pdf_text_required')
            if re.search(r'(?i)this pdf (?:file is|document has been) protected', text):
                raise IngestionError('pdf_protected')
            remaining -= len(text)
            if remaining < 0:
                raise IngestionError('pdf_too_large')
            contents.append(dict(kind='document', startPageNumber=number, endPageNumber=number, markdown=text))
        if len(contents) != pages:
            raise IngestionError('incomplete_analysis')
        return FileAnalysis(self.tenant, path, hashlib.sha256(data).hexdigest(), 'local-pdf', pypdf.__version__, contents)


def create_preview(directory, *, personal_uploads=False):
    if (any(os.getenv(key) for key in ('WEBSITE_HOSTNAME', 'CONTAINER_APP_NAME', 'FDE_ENTRA_API_ID', 'FDE_IDENTITY_CLIENT_ID'))
            or os.getenv('FDE_RUN_LIVE') != '0' or os.getenv('OTEL_SDK_DISABLED') != 'true'):
        raise ValueError('Use a separate local process with live traffic and telemetry disabled.')
    users = PreviewUsers()
    binary = os.getenv('FDE_LIBRARY_CLAMSCAN')
    scan = clamav_scanner(binary) if binary else fixture_scan
    app = _gateway(users, Path(directory) / 'preview.db', scan=scan, group_ids=users.groups,
                   analyzer=PreviewPdfAnalyzer(users.tenant, scan),
                   history=History(LocalRows(), f'{users.tenant}:{users.audience}', days=90),
                   skills=SkillStore(LocalRows(), f'{users.tenant}:{users.audience}', fetch=offline_fetch))
    library = app.state.library
    catalog = library.catalog
    if personal_uploads:
        catalog.set_policy(ConnectorPolicy(revision=0, personal_sources=True))
    loaded = set()
    loading = asyncio.Lock()

    @app.get('/api/preview/uploads')
    def uploads():
        check_access()
        return dict(scanner='clamav' if binary else 'fixtures',
                    fixtures=[hashlib.sha256(data).hexdigest() for data in (*EXAMPLES.values(), SAMPLE_PDF)])

    @app.get('/api/preview/sample.pdf')
    def pdf():
        check_access()
        return Response(SAMPLE_PDF, media_type='application/pdf',
                        headers={'Content-Disposition': 'attachment; filename="Atlas operations.pdf"'})

    @app.post('/api/preview/examples')
    async def examples():
        if require_action('ask').owner != users.people['member'].owner:
            raise HTTPException(403, 'Choose the preview member.')
        async with loading:
            context = current_user.set(users.people['manager'])
            try:
                for name, original in EXAMPLES.items():
                    if name in loaded:
                        continue
                    path = name + '/Retention.csv'
                    manifest = dict(path=path, size=len(original), digest=hashlib.sha256(original).hexdigest())
                    draft = catalog.authorize(Authorization(provider='folder', authorize_sample=True))
                    key = draft['id']
                    saved = catalog.save(key, SourceEdit(revision=draft['revision'], name=name, scope=UPLOAD,
                                         audience='group', group_id='platform', refresh='manual', synthetic=True, files=[manifest]))
                    request = catalog.change(key, 'submit', SourceCommand(revision=saved['revision'], reviewed=True))
                    approval = current_user.set(users.people['admin'])
                    try:
                        approved = catalog.change(key, 'approve', SourceCommand(revision=request['revision'], reviewed=True))
                    finally:
                        current_user.reset(approval)
                    uploaded = catalog.quarantine(key, approved['revision'], 0, original)
                    await screen_file(path, original, fixture_scan)
                    cleared = catalog.record_scan(key, uploaded['revision'], 0, None)
                    library.start(key, SourceCommand(revision=cleared['revision'], reviewed=True))
                    await asyncio.gather(*library.tasks)
                    if not any(source['id'] == key and source['searchable'] for source in catalog.listing()['sources']):
                        raise HTTPException(503, 'Sample publication failed.')
                    loaded.add(name)
            finally:
                current_user.reset(context)
        return dict(count=len(loaded))

    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8137)
    parser.add_argument('--personal-uploads', action='store_true', help='Enable personal uploads in this disposable preview only')
    args = parser.parse_args()
    with TemporaryDirectory(prefix='fde-knowledge-preview-') as directory:
        app = create_preview(directory, personal_uploads=args.personal_uploads)
        uvicorn.run(app, host='127.0.0.1', port=args.port, proxy_headers=False, access_log=False)