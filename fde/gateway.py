"""Common request validation and signed browser access, independent of the workspace store."""

import asyncio
import json
from contextlib import nullcontext

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict

from . import browser
from .identity import current_user, principal
from .runtime import ROOT


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def browser_app(lifespan, *, auth=None, connections=None, dependencies=None, app_service=None):
    public_paths = {'/', '/icons.svg', '/auth/config', '/auth/return', '/msal-browser.js', '/solo-markdown.js', '/healthz'}

    async def authorize(request: Request, call_next):
        user = None
        if auth and request.url.path not in public_paths:
            try:
                user = await asyncio.to_thread(auth.verify, request.headers.get("authorization", ""))
            except HTTPException as error:
                return JSONResponse({"detail": error.detail}, status_code=error.status_code,
                                    headers={"Cache-Control": "no-store"})
        identity = current_user.set(user)
        owner = principal.set(user.owner if user else None)
        try:
            with connections.bind(request.headers["authorization"].partition(" ")[2]) if user and connections is not None else nullcontext():
                return await call_next(request)
        finally:
            principal.reset(owner)
            current_user.reset(identity)

    app = browser.browser_app(lifespan, app_service=app_service, dependencies=dependencies,
                              auth_host=auth.host if auth else None, workspace=authorize)

    @app.get("/auth/config")
    def auth_config():
        if not auth:
            return {"enabled": False}
        return dict(enabled=True, tenant=auth.tenant, client=auth.client, scope=f"api://{auth.audience}/access_as_user")

    if auth:
        from research.topology import ICONS

        artwork = json.loads((ROOT / 'research/azure2.json').read_text(encoding='utf-8'))
        icons = {kind: artwork[name] for kind, name in ICONS.items() if name in artwork}
        public_paths.update(('/fde-topology.js', '/fde-layout.js'))
        public_paths.update(f'/fde-azure2/{kind}.svg' for kind in icons)

        @app.get('/fde-azure2/{kind}.svg')
        def diagram_icon(kind: str):
            if kind not in icons:
                raise HTTPException(404, 'Unknown diagram icon.')
            return Response(icons[kind], media_type='image/svg+xml')

        @app.get('/fde-layout.js')
        def layout():
            return FileResponse(ROOT / 'node_modules/elkjs/lib/elk.bundled.js', media_type='text/javascript')

        @app.get('/fde-topology.js')
        def diagram():
            return FileResponse(ROOT / 'research/topology.js', media_type='text/javascript')

        @app.get("/solo-markdown.js")
        def markdown():
            return FileResponse(ROOT / "node_modules/marked/lib/marked.esm.js", media_type="text/javascript")

    @app.get("/msal-browser.js")
    def auth_script():
        return FileResponse(ROOT / "node_modules/@azure/msal-browser/lib/msal-browser.min.js", media_type="text/javascript")

    @app.get("/auth/return")
    def auth_return():
        return Response("<!doctype html><title>Microsoft sign-in</title>", media_type="text/html")

    return app