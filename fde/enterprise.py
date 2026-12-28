"""Single-tenant workspace routes. Offline and Azure factories are deliberately distinct."""

import asyncio
import hashlib
import io
import os
import secrets
from contextlib import asynccontextmanager
from contextvars import Context
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, Header, HTTPException, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import Field, UUID4

from . import dialogue, ingestion
from .azure_catalog import ScanCheck
from .external import MAX_REPO_FILES, DismissLocation, LocationLookup, LocationRequest, PersonalRepository, RegisterLocation, SiteLookup
from .gateway import Input, browser_app
from .graph_checks import Digest
from .identity import EnterpriseEntra, check_access, current_user, permissions, require_action
from .library import Library
from .onboarding import Authorization, ConnectorPolicy, SourceCatalog, SourceCommand, SourceEdit
from .runtime import ROOT, public_question


FilePosition = Annotated[int, Path(ge=0, lt=MAX_REPO_FILES)]


class LocationDraft(Authorization):
    snapshot: Digest


def sample_pdf(*, verification=False):
    import pypdf
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = pypdf.PdfWriter()
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'),
                             NameObject('/BaseFont'): NameObject('/Helvetica')})
    pages = [('Maintenance window', 'Atlas schedules platform updates on Tuesdays at 02:00 UTC.'),
             ('Backup retention', 'Atlas keeps daily Azure Backup recovery points for 45 days.')]
    for number, (title, text) in enumerate(pages, 1):
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        body = (f'BT /F1 11 Tf 56 724 Td (ATLAS   /   SYNTHETIC OPERATIONS GUIDE   /   {number}) Tj '
                f'0 -64 Td /F1 26 Tf ({title}) Tj 0 -40 Td /F1 14 Tf ({text}) Tj ')
        if verification and number == 2:
            body += f'0 -32 Td (Verification code: FDE-{secrets.token_hex(5).upper()}) Tj '
        stream = DecodedStreamObject()
        stream.set_data((body+'ET').encode('ascii'))
        page.replace_contents(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


class Question(Input):
    question: str = Field(min_length=1, max_length=4000)


class LocationCheck(Input):
    revision: int = Field(ge=1, strict=True)
    name: str = Field(pattern=r'^[a-z][a-z0-9-]{1,47}$')


class GraphExport(Input):
    binding: Digest
    manifest: Digest
    revision: int = Field(ge=1, strict=True)
    reviewed: bool = Field(strict=True)


def job_owner():
    user = require_action("ask")
    return hashlib.sha256(f"enterprise:{user.owner}".encode()).hexdigest()


async def rehearsal(payload, checkpoint, publish):
    return dict(type="result", text="Offline job completed. No model or knowledge source was called.")


def create_app(database=None, *, scan=None, analyzer=None, index=None, group_ids=None, learn=dialogue.offline_learn, model=None):
    auth = EnterpriseEntra.from_env()
    if group_ids is None:
        group_ids = {key: value for key in ('platform', 'operations')
                     if (value := os.getenv('FDE_GROUP_' + key.upper() + '_ID'))}
    if scan is None and os.getenv("FDE_LIBRARY_CLAMSCAN"):
        scan = ingestion.clamav_scanner(os.environ["FDE_LIBRARY_CLAMSCAN"])
    return _gateway(auth, database, scan=scan, analyzer=analyzer, index=index, group_ids=group_ids, learn=learn, model=model)


def _gateway(auth, database, *, scan, group_ids, analyzer=None, index=None, learn=dialogue.offline_learn, model=None, history=None):
    from .jobs import Jobs, Workers

    if (os.getenv("FDE_RUN_LIVE") != "0" or os.getenv("FDE_PILOT_LIVE", "0") != "0"
            or getattr(index, "offline", True) is not True
            or any(os.getenv(name) for name in ("FOUNDRY_AGENT_ID", "FDE_PILOT_GATEWAY", "FDE_HOSTED_ENDPOINT", "FDE_PUBLIC_ENDPOINT"))):
        raise ValueError("Enterprise checks require an isolated offline gateway.")
    jobs = Jobs(database or ROOT / ".fde" / "enterprise" / "checks.db")
    workers = Workers(jobs, rehearsal)
    catalog = SourceCatalog(jobs.path.with_suffix(".knowledge.db"), auth.tenant, auth.audience, group_ids=group_ids)
    library = Library(catalog, analyzer=analyzer, index=index)
    chat = dialogue.Dialogue(library, learn=learn, model=model, history=history)

    @asynccontextmanager
    async def lifespan(app):
        async with workers.lifespan():
            await asyncio.to_thread(library.recover)
            await chat.invalidate()
            try:
                yield
            finally:
                await chat.close()
                await library.close()

    app = workspace_routes(auth, library, chat, lifespan, scan=scan, analyzer=analyzer)
    rehearsal_routes(app, jobs, workers)
    return app


def workspace_routes(auth, library, chat, lifespan, *, scan=None, analyzer=None, azure=False, proxy_peer=None):
    if azure and (not isinstance(auth, EnterpriseEntra) or not auth.host or not chat.model or chat.learn is dialogue.offline_learn):
        raise ValueError('Azure requires signed enterprise users and Azure services.')
    catalog = library.catalog
    scanning = asyncio.Lock()
    page = (ROOT / 'fde' / 'enterprise.html').read_text(encoding='utf-8')
    page = page.replace('FDE_BROWSER_MODE', 'azure' if azure else 'preview' if auth.host is None else 'entra')
    app = browser_app(lifespan, auth=auth, connections=catalog.connectors if azure else None)
    app.state.library = library
    app.state.chat = chat
    dialogue.register(app, chat)

    @app.middleware("http")
    async def secure_request(request: Request, call_next):
        if (azure and proxy_peer and request.scope['scheme'] == 'http' and request.client
                and request.client.host == proxy_peer and request.client.port > 0
                and request.headers.getlist('host') == [auth.host]
                and request.headers.getlist('x-forwarded-proto') == ['https']):
            request.scope['scheme'] = 'https'
        if auth.host is None:
            if (not request.client or request.client.host != '127.0.0.1' or request.url.hostname != '127.0.0.1'
                    or request.headers.get('sec-fetch-site', 'none') not in ('none', 'same-origin')
                    or any(key in request.headers for key in ('forwarded', 'x-forwarded-for', 'x-forwarded-host'))):
                return JSONResponse({"detail": "Local preview only."}, status_code=403)
        elif request.url.scheme != "https":
            return JSONResponse({"detail": "Invalid enterprise request."}, status_code=400)
        if azure and (len(request.headers.getlist('host')) != 1 or len(request.headers.getlist('origin')) > 1
                      or request.headers.getlist('x-forwarded-proto') not in ([], ['https'])):
            return JSONResponse({'detail': 'Invalid enterprise request.'}, status_code=400)
        if len(request.headers.getlist("authorization")) > 1:
            return JSONResponse({"detail": "Invalid enterprise request."}, status_code=400)
        try:
            response = await call_next(request)
            if azure and request.url.path == '/' and 'Content-Security-Policy' in response.headers:
                response.headers['Content-Security-Policy'] = response.headers['Content-Security-Policy'].replace(
                    "connect-src 'self' ", "connect-src 'self' https://raw.githubusercontent.com https://api.github.com ")
            return response
        except Exception:
            if not azure:
                raise
            return JSONResponse({'detail': 'The enterprise service is unavailable.'}, status_code=503,
                                headers={'Cache-Control': 'no-store'})

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, error):
        return JSONResponse({"detail": "Invalid enterprise request."}, status_code=422)

    @app.get("/")
    def home():
        return HTMLResponse(page.replace("FDE_SCRIPT_NONCE", secrets.token_urlsafe(24)))

    @app.get("/api/session")
    def session():
        check_access()
        user = current_user.get()
        with catalog.transaction() as connection:
            policy = catalog.policy(connection)
        result = dict(roles=sorted(user.roles), permissions=sorted(permissions(user, personal_sources=policy.personal_sources)), offline=not azure)
        return dict(result, chat_history=True) if chat.history else result

    @app.get("/api/knowledge/policy")
    def connector_policy():
        check_access()
        with catalog.transaction() as connection:
            return catalog.policy(connection)

    @app.put("/api/knowledge/policy")
    async def update_policy(change: ConnectorPolicy):
        require_action("configure_connectors")
        policy = await asyncio.to_thread(catalog.set_policy, change)
        if not policy.personal_sources:
            await chat.invalidate()
        return policy

    @app.get("/api/knowledge")
    def knowledge():
        result = dict(catalog.listing(), configured_groups=sorted(library.groups))
        if azure:
            intake = catalog.intake_status()
            return dict(result, intake=intake, scanner_available=intake['online'] and intake['receipts'] and result['delivery_verified'],
                        analyzer_available=intake['documents'])
        return dict(result, scanner_available=scan is not None, analyzer_available=analyzer is not None)

    @app.get("/api/knowledge/available")
    def available_sources():
        return library.choices(require_action("ask"))

    @app.get("/api/knowledge/sources/{source_id}/preview")
    def preview_source(source_id: UUID4, revision: int):
        return library.preview(require_action("ask"), source_id.hex, revision)

    if azure:
        @app.get('/api/knowledge/test.pdf')
        def test_document():
            with catalog.transaction() as connection:
                _, actions = catalog.access(connection)
                if not catalog.audiences('folder', actions):
                    raise HTTPException(403, 'An approved folder audience is required.')
            return Response(sample_pdf(verification=True), media_type='application/pdf', headers={
                'Cache-Control': 'no-store', 'Content-Disposition': 'attachment; filename="Atlas verification.pdf"'})

        @app.get('/api/knowledge/processing')
        def processing():
            return catalog.processing_status()

        if catalog.scan_required:
            @app.post('/api/knowledge/processing/scan-check', status_code=202)
            def start_scan_check(command: ScanCheck):
                return catalog.start_scan_check(command)

        @app.get('/api/knowledge/search-capacity')
        async def search_capacity():
            user = require_action('configure_connectors')
            if not user.owner.startswith(catalog.installation + ':'):
                raise HTTPException(403, 'This installation requires its nominated administrator.')
            try:
                async with asyncio.timeout(10):
                    report = await library.index.capacity()
            except Exception:
                raise HTTPException(503, 'Search service statistics unavailable.') from None
            check_access()
            return report

        @app.post('/api/knowledge/github/snapshots', status_code=201)
        def import_repository(data: PersonalRepository):
            return catalog.import_repository(data)

        @app.get('/api/knowledge/locations')
        def provider_locations():
            return catalog.location_registry()

        @app.post('/api/knowledge/locations', status_code=201)
        def register_location(data: RegisterLocation):
            return catalog.register_location(data)

        @app.post('/api/knowledge/locations/resolve')
        def resolve_location(data: LocationLookup):
            return catalog.resolve_location(data)

        @app.post('/api/knowledge/locations/sharepoint/libraries')
        def site_libraries(data: SiteLookup):
            return catalog.resolve_location(data)

        @app.post('/api/knowledge/locations/requests', status_code=201)
        def request_location(data: LocationRequest):
            return catalog.request_location(data)

        @app.post('/api/knowledge/locations/requests/{name}/dismiss')
        def dismiss_location(name: str, data: DismissLocation):
            return catalog.dismiss_location(name, data)

        @app.post('/api/knowledge/locations/{name}/draft', status_code=201)
        def draft_location(name: str, data: LocationDraft):
            return catalog.authorize(data, location=name)

        @app.post('/api/knowledge/locations/{name}/revoke')
        async def revoke_location(name: str, data: SourceCommand):
            result = await asyncio.to_thread(catalog.revoke_location, name, data)
            await chat.invalidate()
            return result

        @app.post('/api/knowledge/sources/{source_id}/check-location')
        def check_location(source_id: UUID4, data: LocationCheck):
            return catalog.check_location(source_id.hex, data.revision, data.name)

        @app.get('/api/knowledge/sources/{source_id}/sync-manifest')
        def sync_manifest(source_id: UUID4, revision: int):
            return catalog.sync_manifest(source_id.hex, revision)

        @app.post('/api/knowledge/sources/{source_id}/verify-index')
        async def verify_index(source_id: UUID4, data: SourceCommand):
            result = await library.recheck_index(require_action('ask'), source_id.hex, data)
            if not result['verified']:
                await chat.invalidate()
            return result

        @app.get('/api/knowledge/sources/{source_id}/graphs')
        async def graph_status(source_id: UUID4, revision: int):
            return await library.graph_status(require_action('ask'), source_id.hex, revision)

        @app.post('/api/knowledge/sources/{source_id}/graphs/export')
        def graph_export(source_id: UUID4, data: GraphExport):
            require_action('configure_connectors')
            archive = library.graph_archive(require_action('ask'), source_id.hex, data)
            return Response(archive, media_type='application/zip',
                            headers={'Content-Disposition':'attachment; filename="graph-text.zip"'})

    @app.get("/api/knowledge/sources/{source_id}/original/{position}")
    def original(source_id: UUID4, position: FilePosition, revision: int):
        path, content = library.original(require_action("ask"), source_id.hex, revision, position)
        filename = quote(path.rsplit('/', 1)[-1], safe='')
        return Response(content, media_type="application/octet-stream",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})

    @app.post("/api/knowledge/sources", status_code=201)
    def authorize_source(data: Authorization):
        return catalog.authorize(data)

    @app.put("/api/knowledge/sources/{source_id}")
    def save_source(source_id: UUID4, data: SourceEdit):
        return catalog.save(source_id.hex, data)

    @app.put("/api/knowledge/sources/{source_id}/files/{position}")
    async def upload_file(source_id: UUID4, position: FilePosition, revision: int, request: Request):
        limit = await asyncio.to_thread(catalog.upload_size, source_id.hex, revision, position)
        if request.headers.get("content-type") != "application/octet-stream" or "content-encoding" in request.headers:
            raise HTTPException(415, "Expected an unencoded binary file.")
        length = request.headers.get("content-length")
        if length is not None and length != str(limit):
            raise HTTPException(422, [dict(index=position, reason="invalid_size")])
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > limit:
                raise HTTPException(413, [dict(index=position, reason="invalid_size")])
            data.extend(part)
        return await asyncio.to_thread(catalog.quarantine, source_id.hex, revision, position, bytes(data))

    @app.post("/api/knowledge/sources/{source_id}/files/{position}/scan")
    async def scan_file(source_id: UUID4, position: FilePosition, data: SourceCommand):
        if azure:
            if not catalog.scan_required:
                raise HTTPException(404, 'File scanning is not enabled for this pilot.')
            raise HTTPException(409, 'Only a matching Defender event can release this upload.')
        if scan is None:
            raise HTTPException(503, "No scanner configured. Files remain quarantined.")
        if scanning.locked():
            raise HTTPException(429, "Scanner busy. Retry the pending files.", headers={"Retry-After": "5"})
        async with scanning:
            return await inspect_upload(source_id, position, data)

    async def inspect_upload(source_id, position, data):
        entry = await asyncio.to_thread(catalog.quarantined_file, source_id.hex, data.revision, position)
        original = entry["original"]
        digest = await asyncio.to_thread(hashlib.sha256, original)
        reason = None
        if len(original) != entry["size"] or digest.hexdigest() != entry["digest"]:
            reason = "content_mismatch"
        else:
            try:
                inspection = ingestion.screen_file(entry["path"], original, scan, image_kind=entry["image_kind"])
                await asyncio.create_task(inspection, context=Context())
            except ingestion.IngestionError as error:
                reason = str(error)
        return await asyncio.to_thread(catalog.record_scan, source_id.hex, data.revision, position, reason)

    @app.post("/api/knowledge/sources/{source_id}/publish", status_code=202)
    async def publish(source_id: UUID4, data: SourceCommand):
        if azure:
            return await library.publish(source_id.hex, data)
        return library.start(source_id.hex, data)

    @app.post("/api/knowledge/sources/{source_id}/{action}")
    async def change_source(source_id: UUID4, action: str, data: SourceCommand):
        result = await asyncio.to_thread(catalog.change, source_id.hex, action, data)
        if action in ("pause", "disconnect", "revise", "sync") and not result.get('unchanged'):
            await chat.invalidate()
        return result

    return app


def rehearsal_routes(app, jobs, workers):
    from .jobs import Conflict, Full

    @app.post("/api/jobs", status_code=202)
    async def submit(data: Question, idempotency_key: UUID4 = Header(), owner=Depends(job_owner)):
        public_question(data.question)
        ticket = {"question_digest": hashlib.sha256(data.question.encode()).hexdigest()}
        try:
            job = await asyncio.to_thread(jobs.submit, owner, idempotency_key.hex, ticket)
        except Conflict:
            raise HTTPException(409, "This request ID already belongs to a different question.") from None
        except Full:
            raise HTTPException(429, "The job queue is full.") from None
        workers.wake.set()
        return {"id": job}

    def visible(state):
        check_access()
        if not state:
            raise HTTPException(404, "Unknown or expired job.")
        return state

    @app.get("/api/jobs/{job}")
    def status(job: UUID4, owner=Depends(job_owner)):
        return visible(jobs.read(owner, job.hex))

    @app.delete("/api/jobs/{job}")
    async def cancel(job: UUID4, owner=Depends(job_owner)):
        return visible(await workers.cancel(owner, job.hex))

    @app.post("/api/jobs/{job}/resume")
    async def resume(job: UUID4, owner=Depends(job_owner)):
        state = visible(await asyncio.to_thread(jobs.resume, owner, job.hex))
        workers.wake.set()
        return state

    return app