"""Shared browser assets and same-origin API boundary."""

from contextlib import nullcontext
from functools import cache
from xml.etree import ElementTree

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .runtime import ROOT, SourceError
from .version import BUILD


AZURE_ICONS = {
    "external": "identity/Users", "web_app": "app_services/App_Services",
    "storage": "storage/Storage_Accounts", "vault": "security/Key_Vaults",
    "virtual_network": "networking/Virtual_Networks", "identity": "identity/Managed_Identities",
    "service_bus": "integration/Service_Bus", "logs": "analytics/Log_Analytics_Workspaces",
    "monitor": "devops/Application_Insights", "other": "general/Resource_Groups",
}


@cache
def icon_sprite() -> bytes:
    directory = ROOT / "node_modules" / "@fluentui" / "svg-icons" / "icons"
    controls = {
        "menu": "navigation", "search": "search", "x": "dismiss", "plus": "add", "landmark": "building_bank",
        "flask-conical": "beaker", "folder-pen": "edit", "activity": "pulse",
        "download": "arrow_download", "trash-2": "delete", "panel-right": "panel_right", "paperclip": "attach",
        "database": "database", "wand-sparkles": "apps", "list-checks": "shield_checkmark", "square": "stop",
        "pause": "pause", "play": "play",
        "arrow-left": "arrow_left", "move-right": "arrow_right", "arrow-up-right": "arrow_up_right",
        "arrow-up-down": "arrow_sort", "pencil": "edit", "copy": "copy", "pin": "pin", "settings-2": "settings",
        "refresh-cw": "arrow_clockwise", "history": "history", "file-search": "document_search", "notepad-text": "note",
        "messages-square": "chat_multiple", "upload": "arrow_upload", "check": "checkmark", "book-open": "book_open",
        "moon": "weather_moon", "sun": "weather_sunny", "desktop": "desktop", "file-text": "document_text",
        "table-2": "table", "file-pen-line": "document_edit", "clipboard-list": "clipboard", "tasks": "task_list_square_ltr",
        "topology": "diagram", "zoom-in": "zoom_in", "zoom-out": "zoom_out", "fit": "arrow_fit_in",
        "expand": "full_screen_maximize", "collapse": "full_screen_minimize", "json": "braces", "save": "save",
    }
    compact = {
        "chevron-right": "chevron_right", "chevron-down": "chevron_down", "external-link": "open", "lock": "lock_closed",
        "folder": "folder", "message-square-text": "chat", "info": "info",
    }
    states = {"active-chat": "chat", "verified": "checkmark_circle", "warning": "warning", "error": "dismiss_circle"}
    providers = {
        "learn": "book_open_globe", "file-up": "document_arrow_up", "notebook-pen": "notebook", "foundry": "cube_multiple",
        "mail": "mail", "teams": "people_team", "cloud": "cloud", "folders": "library",
    }
    variants = {"16_regular": compact, "16_filled": states, "20_regular": controls, "20_filled": {"send-horizontal": "send"},
                "24_regular": {"chats": "chat_multiple"}, "24_filled": {"agent": "cloud_cube", **providers},
                "48_filled": {"workspace": "cloud_cube"}}
    sprite = ElementTree.Element("svg", xmlns="http://www.w3.org/2000/svg")
    for variant, names in variants.items():
        for name, glyph in names.items():
            asset = ElementTree.parse(directory / f"{glyph}_{variant}.svg").getroot()
            symbol = ElementTree.SubElement(sprite, "symbol", id=name, viewBox=asset.attrib["viewBox"], fill="currentColor")
            symbol.extend(asset)
    return ElementTree.tostring(sprite, encoding="utf-8")


def browser_app(lifespan, *, app_service=None, dependencies=None, auth_host=None, workspace=None):
    if auth_host and not workspace:
        raise ValueError("An authenticated host requires workspace authorization.")
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, dependencies=dependencies)
    host = app_service.host if app_service else auth_host
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[host] if host else ["localhost", "127.0.0.1"])

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        origin = request.headers.get("origin")
        expected = f"https://{host}" if host else f"http://{request.headers.get('host')}"
        if origin and origin != expected:
            return JSONResponse({"detail": "Invalid workspace origin"}, status_code=403)
        if request.method != "GET" and request.headers.get("x-fde") != "workspace":
            return JSONResponse({"detail": "Missing workspace header"}, status_code=403)
        with app_service.request_scope() if app_service else nullcontext():
            response = await workspace(request, call_next) if workspace else await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
        )
        if auth_host:
            response.headers["Content-Security-Policy"] += ("; connect-src 'self' https://login.microsoftonline.com; "
                                                          "frame-src 'self' https://login.microsoftonline.com")
            if request.url.path == "/auth/return":
                response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'self'"
        return response

    @app.exception_handler(SourceError)
    async def source_error(request, error):
        return JSONResponse({"detail": str(error)}, status_code=422)

    @app.get("/healthz")
    def health():
        return {"ready": True, "version": BUILD}

    @app.get("/icons.svg")
    def icons():
        return Response(icon_sprite(), media_type="image/svg+xml")

    return app