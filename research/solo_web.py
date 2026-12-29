"""Local FDE API with explicit public follow-up context, no workspace history or case storage."""

import asyncio
import base64
import binascii
import json
import os
import re
import secrets
from contextlib import asynccontextmanager, nullcontext
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError
from pydantic import BaseModel, Field, ValidationError

from fde import learn
from fde.model import ModelUnavailable
from fde.runtime import QUESTION_LIMIT, public_question
from fde.version import BUILD
from fde.skills import MAX_SKILLS
from fde.vendors import PREFIXES
from research import agent, focused, local_skills, solo, solo_flexible, topology


LegacyMode = Literal["structured", "simplified", "research"]
Mode = Literal[LegacyMode, "focused"]
RESEARCH_MODES = ("research", "focused")
ATTACHMENT_MIB = 10
ATTACHMENT_MAX_FILES = 5
ATTACHMENT_BYTES = ATTACHMENT_MIB * 1024 * 1024
ATTACHMENT_ENCODED_BYTES = 4 * ((ATTACHMENT_BYTES + 2) // 3)
ATTACHMENT_REQUEST_BYTES = ATTACHMENT_ENCODED_BYTES + 4 * (ATTACHMENT_MAX_FILES - 1) + 1024 * 1024
ATTACHMENT_SIGNATURES = {'application/pdf': b'%PDF-', 'image/png': b'\x89PNG\r\n\x1a\n', 'image/jpeg': b'\xff\xd8\xff'}
ATTACHMENT_FIELDS = {'attachments', 'public_attachment', 'attachment_type', 'attachment_data'}


def question_references(question):
    links = {}

    def replace(match):
        value = match[0].rstrip('.,;!?')
        try:
            parts = urlsplit(value)
            canonical = learn.article_url(value)
        except ValueError:
            canonical = ''
        if not canonical or not learn.is_guide_url(canonical + ('?' + parts.query if parts.query else '')):
            raise HTTPException(422, 'Use a public HTTPS Microsoft Learn article link with no query parameters except a documentation view.')
        if parts.query:
            canonical += '?' + parts.query
        if canonical not in links:
            if len(links) == 3:
                raise HTTPException(422, 'Include at most three Microsoft Learn links per question.')
            links[canonical] = None
        return match[0][len(value):]

    clean = re.sub(r'https?://[^\s<>\[\]()`"\']+', replace, question, flags=re.I).strip()
    if links and not any(character.isalnum() for character in clean):
        raise HTTPException(422, 'Add a question alongside the Microsoft Learn link.')
    return clean, tuple(links)


def pop_attachments(payload):
    if not isinstance(payload, dict) or payload.pop('public_attachment', None) is not True:
        raise HTTPException(422, 'Confirm that all attachments are public or synthetic.')
    if 'attachments' in payload:
        files = payload.pop('attachments')
        if 'attachment_type' in payload or 'attachment_data' in payload:
            raise HTTPException(422, 'Use only one attachment format.')
    else:
        files = [dict(type=payload.pop('attachment_type', None), data=payload.pop('attachment_data', None))]
    if not isinstance(files, list) or not 1 <= len(files) <= ATTACHMENT_MAX_FILES:
        raise HTTPException(422, f'Attach between 1 and {ATTACHMENT_MAX_FILES} files.')
    parts = []
    total = 0
    for index, item in enumerate(files, 1):
        if not isinstance(item, dict) or item.keys() != {'type', 'data'}:
            raise HTTPException(422, f'Invalid attachment {index}.')
        media_type, encoded = item['type'], item['data']
        if (not isinstance(media_type, str) or media_type not in ATTACHMENT_SIGNATURES
                or not isinstance(encoded, str) or len(encoded) > ATTACHMENT_ENCODED_BYTES):
            raise HTTPException(422, f'Attachment {index} must be a PDF, PNG, or JPEG up to {ATTACHMENT_MIB} MiB.')
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(422, f'Attachment {index} could not be decoded.') from None
        total += len(raw)
        if total > ATTACHMENT_BYTES:
            raise HTTPException(422, f'Attachments must total at most {ATTACHMENT_MIB} MiB.')
        if not raw.startswith(ATTACHMENT_SIGNATURES[media_type]):
            raise HTTPException(422, f'Attachment {index} does not match its file type.')
        uri = f'data:{media_type};base64,{encoded}'
        if media_type == 'application/pdf':
            filename = 'attachment.pdf' if len(files) == 1 else f'attachment-{index}.pdf'
            parts.append(dict(type='input_file', filename=filename, file_data=uri))
        else:
            parts.append(dict(type='input_image', detail='auto', image_url=uri))
    return parts


class PublicRequest(BaseModel, extra="forbid", strict=True, str_strip_whitespace=True):
    question: str = Field(min_length=1, max_length=4000)
    public_metered: bool
    request_review: bool = False
    web_search: bool = False


class LegacyQuestion(PublicRequest):
    mode: LegacyMode
    context: solo.PublicContext = Field(default_factory=list)


class Question(LegacyQuestion):
    mode: LegacyMode = "structured"


class FocusedQuestion(PublicRequest):
    mode: Literal["focused"] = "focused"
    web_search: bool = True
    context: focused.PublicContext = Field(default_factory=list)
    include_topology: bool = True


class PublicSiteQuestion(FocusedQuestion):
    web_search: Literal[False] = False
    skill_edits: dict[str, local_skills.Content] = Field(default_factory=dict, max_length=16)


class EnterpriseQuestion(PublicSiteQuestion):
    """The organization's administrator can also add skills and turn bundled ones off."""
    question: str = Field(min_length=1, max_length=QUESTION_LIMIT)
    skill_edits: dict[str, local_skills.Content | None] = Field(default_factory=dict, max_length=MAX_SKILLS)
    vendors: list[Literal[tuple(PREFIXES)]] = Field(default_factory=lambda: list(PREFIXES), min_length=1, max_length=len(PREFIXES))


class Review(BaseModel, extra="forbid", strict=True):
    ticket: str = Field(max_length=64)
    approved: bool


REJECTION_CODES = {
    "content_filter", "content_policy_violation", "responsibleaipolicyviolation", "invalid_prompt",
    "invalid_encrypted_content", "context_length_exceeded", "string_above_max_length", "array_above_max_length",
    "invalid_function_parameters", "invalid_tool_call", "invalid_tool_output", "tool_call_not_found",
    "item_not_found", "invalid_request_error", "invalid_parameter", "unsupported_parameter", "unknown_parameter",
    "missing_required_parameter", "unsupported_value", "invalid_value", "invalid_type", "invalid_json",
}
REQUEST_FIELD = re.compile(
    r"(?:input|tools|tool_choice|parallel_tool_calls|include|model|store|reasoning|max_output_tokens|previous_response_id)"
    r"(?:\[\d{1,5}\]|\.(?:\d{1,5}|type|id|call_id|name|role|content|text|arguments|output|status|phase|summary|"
    r"encrypted_content|parameters|properties|required|additionalProperties|strict|description|namespace|caller|effort)){0,8}")


def rejection_details(error):
    body = error.body if isinstance(error.body, dict) else {}
    if isinstance(body.get("error"), dict):
        body = body["error"]
    inner = body.get("innererror") or body.get("inner_error")
    codes = [inner.get("code") if isinstance(inner, dict) else None, body.get("code"), error.code,
             body.get("type"), error.type]
    code = next((value.casefold() for value in codes if isinstance(value, str) and value.casefold() in REJECTION_CODES),
                "unspecified")
    details = {"provider_code": code}
    parameter = body.get("param") or error.param
    if isinstance(parameter, str) and REQUEST_FIELD.fullmatch(parameter):
        details["parameter"] = parameter
    return details


def failure_details(error):
    """Never return provider messages or response bodies."""
    if isinstance(error, (APITimeoutError, httpx.TimeoutException)):
        if isinstance(error, httpx.ReadTimeout) or isinstance(error.__cause__, httpx.ReadTimeout):
            return "model_read_timeout", "Timed out waiting for response data from Azure OpenAI."
        return "model_timeout", "The Azure OpenAI request timed out."
    if isinstance(error, (APIConnectionError, httpx.TransportError)):
        return "model_connection", "Could not connect to Azure OpenAI."
    if isinstance(error, APIStatusError):
        if error.status_code == 429:
            return "model_rate_limit", "Azure OpenAI is rate limiting requests (HTTP 429)."
        if error.status_code in (401, 403):
            return "model_access", "Azure OpenAI denied access. Check your sign-in and model permissions."
        return f"model_http_{error.status_code}", f"Azure OpenAI returned HTTP {error.status_code}."
    if isinstance(error, APIError):
        if solo.at_capacity(error):
            return ("model_capacity", "Azure OpenAI is at peak load and kept refusing the request. "
                    "Try again in a few minutes.")
        return "model_response_error", "The Azure OpenAI client could not complete the model response."
    if isinstance(error, solo.OutputLimit):
        return "output_limit", "The model reached its output limit. No partial answer was released."
    if isinstance(error, solo.ResponseFailure):
        return error.code, error.reasons[error.code]
    if isinstance(error, ModelUnavailable):
        return "incomplete", "FDE could not complete or validate the requested step."
    return "run_failed", "FDE could not finish. Check public research access, Microsoft Learn and the Azure model connection."


def create_app(model, *, app_service=None):
    from fde.browser import browser_app

    if app_service is None:
        solo.check_access()

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await model.close()

    app = browser_app(lifespan, app_service=app_service)
    register(app, model, lambda: 'chat' in os.getenv('FDE_SCOPES', 'chat').split(','), standalone=True, site=app_service)
    return app


def register_pages(app, require_access, *, standalone, local_edits=None):
    @app.get("/solo")
    def page():
        require_access()
        return FileResponse(solo.ROOT / "research" / "solo.html")

    if standalone:
        app.add_api_route("/", page, methods=["GET"])
        artwork = json.loads((solo.ROOT / "research/azure2.json").read_text(encoding="utf-8"))

        @app.get("/fde-azure2/{kind}.svg")
        def azure_icon(kind: str):
            require_access()
            svg = artwork.get(topology.ICONS.get(kind))
            if not svg:
                raise HTTPException(404, "Unknown diagram icon.")
            return Response(svg, media_type="image/svg+xml")

        @app.get("/solo-markdown.js")
        def markdown():
            require_access()
            return FileResponse(solo.ROOT / "node_modules/marked/lib/marked.esm.js", media_type="text/javascript")

        @app.get("/fde-layout.js")
        def layout():
            require_access()
            return FileResponse(solo.ROOT / "node_modules/elkjs/lib/elk.bundled.js", media_type="text/javascript")

        @app.get("/fde-topology.js")
        def diagram():
            require_access()
            return FileResponse(solo.ROOT / "research/topology.js", media_type="text/javascript")

        @app.get("/api/solo/skills")
        async def skills():
            require_access()
            return local_skills.catalog({} if local_edits is None else None)

        @app.post("/api/solo/skills/{name}")
        async def edit_skill(name: str, change: local_skills.Change):
            require_access()
            guide = (await skills()).get(name)
            if not guide:
                raise HTTPException(404, "Skill unavailable.")
            if not guide['editable']:
                raise HTTPException(403, "Pinned guides are read-only.")
            if guide['revision'] != change.revision:
                raise HTTPException(409, "Skill changed. Reload the latest version before saving.")
            if local_edits is None:
                return dict(guide, **change.content.model_dump(), custom=True) if change.content else guide
            if local_edits.locked():
                raise HTTPException(409, "Wait for the current answer before saving changes.")
            try:
                local_skills.save(name, change)
            except OSError:
                raise HTTPException(503, "Unable to save skill edits.") from None
            return local_skills.catalog()[name]


def register(app, model, chat_allowed, *, standalone=False, site=None):
    pending = {}
    running = asyncio.Lock()
    public_slots = asyncio.BoundedSemaphore(2)

    class PublicTurnResponse(StreamingResponse):
        async def __call__(self, scope, receive, send):
            if public_slots.locked():
                response = JSONResponse({'detail': 'Both FDE question slots are busy. Please try again shortly.'},
                                        status_code=429)
                await response(scope, receive, send)
                return
            async with public_slots:
                await asyncio.to_thread(site.reserve)
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    await self.body_iterator.aclose()

    def enabled():
        try:
            solo.check_access()
        except ModelUnavailable:
            return False
        return chat_allowed()

    def require_access():
        if not enabled():
            raise HTTPException(403, "FDE access is disabled.")

    register_pages(app, require_access, standalone=standalone, local_edits=None if site else running)

    @app.get("/api/solo")
    def config():
        require_access()
        settings = dict(model=model.name, max_calls=solo.MAX_CALLS, standalone=standalone, version=BUILD)
        if site:
            settings['public_daily_turns'] = site.daily_turns
        if standalone:
            settings.update(modes=["focused"], default_mode="focused", max_calls=agent.LARGE_DESIGN_BUDGET.calls,
                            diagram_icons=topology.ICONS, research=agent.limits(web=not site))
            if os.getenv('FDE_ATTACHMENTS') == '1':
                settings['attachment_max_bytes'] = ATTACHMENT_BYTES
                settings['attachment_max_files'] = ATTACHMENT_MAX_FILES
        return settings

    @app.get("/api/solo/capabilities")
    async def capabilities(mode: Mode = "focused" if standalone else "structured", web_search: bool | None = None):
        if web_search is None:
            web_search = standalone and not site and mode == 'focused'
        require_access()
        if site and (mode != 'focused' or web_search):
            raise HTTPException(422, 'Unsupported request.')
        if mode != "structured" and not standalone:
            raise HTTPException(422, "This request requires standalone FDE.")
        if web_search and mode not in RESEARCH_MODES:
            raise HTTPException(422, "Web discovery is unavailable for this request.")
        try:
            if mode in RESEARCH_MODES:
                catalog = await agent.capabilities(web_search, focused=mode == "focused")
            else:
                catalog = await solo.capabilities()
            if mode == "simplified":
                solo_flexible.describe_tools(catalog["tools"])
        except (ModelUnavailable, ValueError, OSError):
            raise HTTPException(503, "FDE tool discovery is unavailable.") from None
        require_access()
        return catalog

    @app.post("/api/solo/review")
    async def review(choice: Review):
        require_access()
        if site:
            raise HTTPException(404, 'Review unavailable.')
        decision = pending.pop(choice.ticket, None)
        if decision is None or decision.done():
            raise HTTPException(409, "This review request has expired.")
        decision.set_result(choice.approved)
        return {"accepted": True}

    async def events(data, attachment=None, reference_urls=()):
        queue = asyncio.Queue()
        start = monotonic()
        trace = solo.RunTrace()
        stage = "discovery"
        stage_start = start
        sent = 0
        deadline = asyncio.timeout(agent.turn_seconds())

        def emit(kind, **fields):
            event = dict(type=kind, seconds=round(monotonic() - start, 1), **fields)
            queue.put_nowait(json.dumps(event, ensure_ascii=False) + "\n")

        def progress(step, usage):
            nonlocal stage, stage_start, sent
            require_access()
            if step == 'design' and not site:
                deadline.reschedule(deadline.when() + agent.DESIGN_SECONDS - agent.turn_seconds())
            if step != "writing":
                stage, stage_start = step, monotonic()
            completed = len(trace.activity)
            if step not in ('lead', 'evidence', 'decisions', 'audit', 'synthesis'):
                completed = sent if data.mode in RESEARCH_MODES else max(0, completed - 1)
            receipts = trace.activity[sent:completed]
            sent = completed
            emit("progress", step=step, usage=usage, **({"completed_tools": receipts} if receipts else {}))

        async def approve(deployment, packet):
            require_access()
            ticket = secrets.token_urlsafe(24)
            decision = pending[ticket] = asyncio.get_running_loop().create_future()
            try:
                emit("review", ticket=ticket, model=deployment, packet=packet)
                async with asyncio.timeout(120):
                    return await decision and enabled()
            except TimeoutError:
                return False
            finally:
                pending.pop(ticket, None)

        async def answer():
            try:
                async with deadline:
                    if standalone and data.mode not in RESEARCH_MODES:
                        accepted, _ = await agent.check_scope(model, data.question, data.context, trace, progress)
                        if not accepted:
                            require_access()
                            emit('result', mode=data.mode, lead_outputs=trace.lead_outputs, version=BUILD,
                                 **agent.scope_redirect(trace))
                            return
                    if data.mode != "structured":
                        if data.mode in RESEARCH_MODES:
                            result = await agent.run(model, data.question, context=data.context, progress=progress,
                                                     trace=trace, web=data.web_search, focused=data.mode == "focused",
                                                     include_topology=isinstance(data, FocusedQuestion) and data.include_topology,
                                                     **({'attachment': attachment} if attachment else {}),
                                                     **({'reference_urls': reference_urls} if reference_urls else {}),
                                                     **({'skill_edits': data.skill_edits, 'design': False} if site else {}))
                            result["web_search"] = data.web_search
                        else:
                            result = await solo_flexible.run(model, data.question, context=data.context,
                                                             progress=progress, trace=trace)
                        if not result.get('out_of_scope'):
                            follow_up = focused.follow_up if data.mode == "focused" else solo_flexible.follow_up
                            prior, = follow_up(data.question, result)
                            result["prior_answers"] = [row.model_dump() for row in prior.answers]
                            if reference_urls:
                                result['prior_question'] = prior.question
                    else:
                        result = await solo.run(model, data.question, context=data.context, progress=progress,
                                                approve=approve if data.request_review else None, trace=trace)
                require_access()
                emit("result", mode=data.mode, lead_outputs=trace.lead_outputs, version=BUILD, **result)
            except Exception as error:
                if not enabled():
                    emit("error", code="access_disabled", message="FDE access is disabled.")
                    return
                while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
                    error = error.exceptions[0]
                details = {}
                if deadline.expired():
                    code, message = "turn_timeout", "Time limit reached. No final recommendation."
                else:
                    code, message = failure_details(error)
                    if isinstance(error, APIStatusError) and error.status_code == 400:
                        details = rejection_details(error)
                        if details["provider_code"] != "unspecified":
                            message += " Reason: " + details["provider_code"] + "."
                        if "parameter" in details:
                            message += " Field: " + details["parameter"] + "."
                failed_stage = stage
                elapsed = round(monotonic() - stage_start, 1)
                if trace.timings:
                    details['timings'] = trace.timings
                    last = trace.timings[-1]
                    if last.get('interrupted'):
                        failed_stage, elapsed = last['stage'], round(last['ms'] / 1000, 1)
                if failed_stage in ("lead", "reviewer"):
                    message = f"{failed_stage.title()} request {trace.usage[failed_stage]} ({elapsed} s): {message}"
                if code == "output_limit" and failed_stage == "lead" and trace.lead_outputs:
                    message += f" Request limit: {trace.lead_outputs[-1]['limit']:,} output tokens."
                emit("error", message=message, code=code, stage=failed_stage, stage_seconds=elapsed,
                     usage=trace.usage, lead_outputs=trace.lead_outputs, activity=trace.activity, **details)
            finally:
                queue.put_nowait(None)

        if not site and running.locked():
            emit("error", message="Another FDE question is running.")
            yield queue.get_nowait()
            return
        async with nullcontext() if site else running:
            job = asyncio.create_task(answer())
            try:
                while (line := await queue.get()) is not None:
                    yield line
            finally:
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    request_type = PublicSiteQuestion if site else (FocusedQuestion | LegacyQuestion if standalone else Question)

    @app.post("/api/solo")
    async def ask(data: request_type):
        return await submit(data)

    @app.post('/api/solo/attachment')
    async def ask_with_attachment(request: Request):
        require_access()
        if not standalone or os.getenv('FDE_ATTACHMENTS') != '1':
            raise HTTPException(404, 'Attachments are not enabled.')
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > ATTACHMENT_REQUEST_BYTES:
                raise HTTPException(413, 'The attachment request is too large.')
            body.extend(chunk)
        try:
            payload = json.loads(body)
            attachments = pop_attachments(payload)
            data = (PublicSiteQuestion if site else FocusedQuestion).model_validate(payload)
        except (ValueError, RecursionError, ValidationError):
            raise HTTPException(422, 'Submit an Azure question and confirm all files are public or synthetic.') from None
        if data.request_review:
            raise HTTPException(422, 'Attachments cannot be used with independent review.')
        return await submit(data, attachments)

    async def submit(data, attachment=None):
        require_access()
        if not data.public_metered:
            raise HTTPException(403, "Confirm a public or synthetic question and metered Azure usage.")
        if data.mode != "structured" and (not standalone or data.request_review):
            raise HTTPException(422, "This request requires standalone FDE without independent review.")
        if data.web_search and data.mode not in RESEARCH_MODES:
            raise HTTPException(422, "Web discovery is unavailable for this request.")
        question, reference_urls = question_references(data.question) if data.mode == 'focused' else (data.question, ())
        public_question(question)
        if reference_urls:
            data = data.model_copy(update={'question': question})
        if site:
            guides = local_skills.catalog()
            if any(not guides.get(name, {}).get('editable') for name in data.skill_edits):
                raise HTTPException(422, 'Unsupported skill edit.')
            return PublicTurnResponse(events(data, attachment, reference_urls), media_type="application/x-ndjson")
        return StreamingResponse(events(data, attachment, reference_urls), media_type="application/x-ndjson")

    return enabled