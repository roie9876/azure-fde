"""Chat-only public job gateway and opt-in local proxy."""

import asyncio
import hashlib
import json
import os
import re
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
from azure.core.exceptions import AzureError
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from fde.browser import browser_app
from fde.runtime import ROOT
from fde.version import BUILD
from pilot.jobs import Conflict, Full, Jobs, Workers
from pilot.runner import JOB_SECONDS, TRACE_NOTICE, prepare, rehearsal
from research import agent, app_service, fde_public, solo_web, topology


JOBS = '/api/solo/jobs'


def identifier(value):
    try:
        parsed = UUID(value)
        if parsed.version == 4:
            return parsed.hex
    except (AttributeError, TypeError, ValueError):
        pass
    raise HTTPException(400, 'Missing or invalid job identifier.')


async def body(request):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > solo_web.ATTACHMENT_REQUEST_BYTES:
            raise HTTPException(413, 'Question and file exceed the request limit.')
        raw.extend(chunk)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(422, 'Expected a JSON question.') from None


class Pilot:
    def __init__(self, database, run=rehearsal, *, parallel=2, capacity=10, seconds=JOB_SECONDS):
        self.jobs = database if hasattr(database, 'claim') else Jobs(database, capacity=capacity)
        self.workers = Workers(self.jobs, run, parallel=parallel, seconds=seconds)
        self.offline = run is rehearsal

    def lifespan(self):
        return self.workers.lifespan()

    async def invoke(self, action, owner, key, data=None):
        owner = hashlib.sha256(identifier(owner).encode()).hexdigest()
        key = identifier(key)
        if action == 'submit':
            await asyncio.to_thread(prepare, data)
            try:
                job = await asyncio.to_thread(self.jobs.submit, owner, key, data)
            except Conflict:
                raise HTTPException(409, 'This request ID already belongs to a different question.') from None
            except Full:
                raise HTTPException(429, 'The pilot queue is full.', headers={'Retry-After': '10'}) from None
            self.workers.wake.set()
            return dict(id=job)
        if action == 'cancel':
            state = await self.workers.cancel(owner, key)
        elif action == 'resume':
            state = await asyncio.to_thread(self.jobs.resume, owner, key)
            self.workers.wake.set()
        elif action == 'status':
            state = await asyncio.to_thread(self.jobs.read, owner, key)
        else:
            raise HTTPException(400, 'Invalid job action.')
        if not state:
            raise HTTPException(404, 'Unknown or expired job.')
        return state


class WebGateway:
    offline = False
    trace_notice = None

    def __init__(self, url):
        if not re.fullmatch(r'https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.azurewebsites\.net', url):
            raise ValueError('Expected an HTTPS FDE App Service origin.')
        self.client = httpx.AsyncClient(base_url=url, follow_redirects=False, timeout=30)

    @asynccontextmanager
    async def lifespan(self):
        async with self.client:
            config = (await self.client.get('/api/solo')).raise_for_status().json()
            if config.get('jobs') != JOBS or config.get('offline') is not False:
                raise RuntimeError('The remote FDE gateway is not active.')
            self.trace_notice = config.get('trace_notice')
            if self.trace_notice not in (None, TRACE_NOTICE):
                raise RuntimeError('Update the local UI to match the remote data notice.')
            yield

    async def invoke(self, action, owner, key, data=None):
        identifier(owner)
        key = identifier(key)
        if action == 'submit':
            await asyncio.to_thread(prepare, data)
        target = JOBS if action == 'submit' else f'{JOBS}/{key}'
        if action == 'resume':
            target += '/resume'
        method = {'submit': 'POST', 'status': 'GET', 'cancel': 'DELETE', 'resume': 'POST'}[action]
        headers = {'X-FDE': 'workspace', 'X-FDE-Pilot': owner, 'Idempotency-Key': key}
        response = await self.client.request(method, target, headers=headers, json=data)
        if response.is_error:
            raise HTTPException(response.status_code, 'The hosted gateway rejected the request.')
        return response.raise_for_status().json()


def capped_designs(run, site):
    """Hosted turns get full design only while the public daily allowance lasts."""

    async def research(ticket, checkpoint, publish):
        if not await asyncio.to_thread(site.design_available):
            ticket = dict(ticket, design=False)

        async def count(event):
            if event.get('type') == 'progress' and event.get('step') == 'design':
                await asyncio.to_thread(site.reserve_design)
            await publish(event)

        try:
            return await run(ticket, checkpoint, count)
        except HTTPException as error:
            return dict(type='error', code='design_limit', message=error.detail)

    return research


def create_app(service=None):
    app_service.require_public_profile()
    if os.getenv('FOUNDRY_AGENT_ID') or os.getenv('CONTAINER_APP_NAME'):
        raise RuntimeError('The browser gateway must run separately from the agent.')
    site = app_service.PublicSite() if os.getenv('WEBSITE_HOSTNAME') else None
    credential = None
    if site:
        from azure.identity import ManagedIdentityCredential
        from pilot.remote import RemoteResearch
        from pilot.storage import BlobJobs

        credential = ManagedIdentityCredential(client_id=os.environ['FDE_IDENTITY_CLIENT_ID'])
        jobs = BlobJobs(os.environ['FDE_JOB_ACCOUNT'], credential, reserve=site.reserve)
        remote = RemoteResearch(os.environ['FDE_HOSTED_ENDPOINT'], credential)
        service = Pilot(jobs, capped_designs(remote, site), parallel=1)
    elif service is None and os.getenv('FDE_PILOT_GATEWAY'):
        service = WebGateway(os.environ['FDE_PILOT_GATEWAY'])
    elif service is None:
        from hosted.background import LocalAgent, create_agent

        service = LocalAgent(create_agent())

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with service.lifespan():
                yield
        finally:
            if credential:
                service.jobs.close()
                credential.close()

    app = browser_app(lifespan, app_service=site)

    @app.exception_handler(AzureError)
    @app.exception_handler(httpx.HTTPError)
    async def dependency_failure(request, error):
        return JSONResponse({'detail': 'Job service unavailable.'}, status_code=503)

    def require_access():
        if os.getenv('FDE_SCOPES', 'chat') != 'chat' or (site and not app_service.active()):
            raise HTTPException(403, 'Only chat is available in the pilot.')

    solo_web.register_pages(app, require_access, standalone=True)

    def trace_notice():
        if site and app_service.trace_public_turns():
            return TRACE_NOTICE
        return getattr(service, 'trace_notice', None)

    @app.get('/pilot.js')
    async def script():
        require_access()
        return FileResponse(ROOT / 'pilot' / 'browser.js', media_type='text/javascript')

    @app.get('/api/solo')
    async def config():
        require_access()
        settings = dict(model='Offline pilot' if service.offline else 'Foundry Hosted Agent', standalone=True,
                        default_mode='focused', modes=['focused'], max_calls=agent.LARGE_DESIGN_BUDGET.calls,
                        public_daily_turns=site.daily_turns if site else None, diagram_icons=topology.ICONS,
                        public_daily_designs=site.daily_designs if site else None, version=BUILD,
                        jobs=JOBS, offline=service.offline, research=agent.limits())
        if os.getenv('FDE_PILOT_ATTACHMENTS') == '1':
            settings['attachment_max_bytes'] = solo_web.ATTACHMENT_BYTES
            settings['attachment_max_files'] = solo_web.ATTACHMENT_MAX_FILES
        if trace_notice():
            settings['trace_notice'] = trace_notice()
        return settings

    @app.get('/api/solo/capabilities')
    async def capabilities():
        require_access()
        if isinstance(service, WebGateway):
            return (await service.client.get('/api/solo/capabilities')).raise_for_status().json()
        if site:
            return await agent.capabilities(False, focused=True)
        server, tools = await agent.tools_for(fde_public.editor_book(''), focused=True, skill_edits={})
        return dict(server=server.name, learn=[], ready=False, **agent.limits(),
                    tools={name: dict(description=spec['description'], inputs=list(spec['parameters']['properties']))
                           for name, spec in tools.items()})

    @app.post(JOBS)
    async def submit(request: Request):
        require_access()
        payload = await body(request)
        if trace_notice() and (not isinstance(payload, dict) or payload.get('trace_notice') != trace_notice()):
            raise HTTPException(409, 'The data notice has changed. Reload before submitting.')
        result = await service.invoke('submit', request.headers.get('X-FDE-Pilot'),
                                      request.headers.get('Idempotency-Key'), payload)
        return JSONResponse(result, status_code=202, headers={'Location': f"{JOBS}/{result['id']}", 'Retry-After': '1'})

    @app.get(JOBS + '/{job}')
    async def status(job: str, request: Request):
        require_access()
        result = await service.invoke('status', request.headers.get('X-FDE-Pilot'), job)
        return JSONResponse(result, headers={'Retry-After': '1'})

    @app.delete(JOBS + '/{job}')
    async def cancel(job: str, request: Request):
        require_access()
        return await service.invoke('cancel', request.headers.get('X-FDE-Pilot'), job)

    @app.post(JOBS + '/{job}/resume')
    async def resume(job: str, request: Request):
        require_access()
        return await service.invoke('resume', request.headers.get('X-FDE-Pilot'), job)

    return app