"""Focused public research used by the hosted agent."""

import asyncio
import json
import os
from time import monotonic
from types import SimpleNamespace

from fastapi import HTTPException
from openai import RateLimitError
from pydantic import ValidationError

from fde.runtime import public_question
from fde.version import BUILD
from research import agent, focused, local_skills, solo, solo_web


JOB_SECONDS = agent.DESIGN_SECONDS
STANDARD_SECONDS = agent.HOSTED_SECONDS
TRACE_NOTICE = 'public-turn-v1'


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


def prepare(payload, kind=solo_web.PublicSiteQuestion):
    if not isinstance(payload, dict):
        raise HTTPException(422, 'Expected a public Azure question.')
    fields = payload.copy()
    if 'trace_notice' in fields and fields.pop('trace_notice') != TRACE_NOTICE:
        raise HTTPException(409, 'The data notice has changed. Reload before submitting.')
    attachments = []
    if solo_web.ATTACHMENT_FIELDS & fields.keys():
        if os.getenv('FDE_PILOT_ATTACHMENTS') != '1':
            raise HTTPException(422, 'Attachments are not enabled.')
        attachments = solo_web.pop_attachments(fields)
    try:
        data = kind.model_validate(fields)
    except (ValidationError, RecursionError):
        raise HTTPException(422, 'Invalid pilot question or context.') from None
    if not data.public_metered or data.request_review:
        raise HTTPException(403, 'Confirm public research without independent review.')
    question, links = solo_web.question_references(data.question)
    public_question(question)
    guides = local_skills.catalog({})
    if kind is solo_web.PublicSiteQuestion and any(not guides.get(name, {}).get('editable') for name in data.skill_edits):
        raise HTTPException(422, 'Unsupported skill edit.')
    return data.model_copy(update={'question': question}), links, attachments


async def rehearsal(payload, checkpoint, publish):
    data, links, attachments = prepare(payload)
    usage = dict(lead=0, reviewer=0, tokens=0, tools=0)
    return dict(type='result', mode='focused', text=(
        f'**Offline check only.** Attachments: {len(attachments)}. Learn links: {len(links)}. '
        f'Prior turns: {len(data.context)}. No model or documentation service was called.'),
        usage=usage, citations={}, unmatched=[], activity=[], prior_answers=[], seconds=0, web_search=False,
        version=BUILD)


class Research:
    def __init__(self, model, *, layout=None, kind=solo_web.PublicSiteQuestion):
        self.model = model
        self.kind = kind
        self.layout = layout

    async def __call__(self, payload, checkpoint, publish, *, design=True):
        data, links, attachments = prepare(payload, self.kind)
        trace = solo.RunTrace()
        start = monotonic()
        pending = asyncio.Queue()
        sent = 0
        limited = False
        execution = asyncio.timeout(STANDARD_SECONDS)

        def progress(step, usage):
            nonlocal sent, limited
            limited = limited or step == 'design_limit'
            if step == 'design':
                execution.reschedule(execution.when() + JOB_SECONDS - STANDARD_SECONDS)
            completed = trace.activity[sent:]
            sent += len(completed)
            pending.put_nowait(dict(type='progress', step=step, usage=usage, completed_tools=completed,
                                    seconds=round(monotonic() - start, 1)))

        async def forward():
            while (event := await pending.get()) is not None:
                await publish(event)

        async def save(evidence):
            await publish(dict(type='checkpoint', evidence=evidence))

        async def create(**options):
            if self.model.name.startswith('fde-pilot-'):
                options.pop('reasoning', None)
            for attempt in range(3):
                try:
                    return await self.model.client.responses.create(**options)
                except RateLimitError as error:
                    if attempt == 2:
                        raise
                    headers = error.response.headers
                    try:
                        delay = (float(headers['retry-after-ms']) / 1000 if 'retry-after-ms' in headers
                                 else float(headers.get('retry-after', 2 ** attempt)))
                    except ValueError:
                        raise error from None
                    if not 0 <= delay <= 60:
                        raise
                    progress('throttled', trace.usage.copy())
                    await asyncio.sleep(max(delay, 2 ** attempt))

        job = SimpleNamespace(seconds=JOB_SECONDS, evidence=checkpoint, checkpoint=save, layout=self.layout)
        model = SimpleNamespace(name=self.model.name, client=SimpleNamespace(responses=SimpleNamespace(create=create)))
        async with asyncio.TaskGroup() as group:
            group.create_task(forward())
            try:
                async with execution:
                    result = await agent.run(model, data.question, context=data.context, focused=True, web=False,
                                             trace=trace, progress=progress, include_topology=data.include_topology,
                                             skill_edits=data.skill_edits, attachment=attachments, reference_urls=links, job=job,
                                             design=design, vendors=getattr(data, 'vendors', None))
                solo.check_access()
                if not result.get('out_of_scope'):
                    prior, = focused.follow_up(data.question, result)
                    result['prior_answers'] = [entry.model_dump() for entry in prior.answers]
                    if links:
                        result['prior_question'] = prior.question
                terminal = dict(type='result', **result)
            except Exception as error:
                while isinstance(error, ExceptionGroup) and len(error.exceptions) == 1:
                    error = error.exceptions[0]
                code, message = solo_web.failure_details(error)
                if execution.expired():
                    code, message = 'turn_timeout', 'Research job deadline reached.'
                terminal = dict(type='error', code=code, message=message, activity=trace.activity,
                                timings=trace.timings, usage=trace.usage, depth=trace.depth)
            finally:
                pending.put_nowait(None)
        return dict(terminal, mode='focused', web_search=False, lead_outputs=trace.lead_outputs,
                    seconds=round(monotonic() - start, 1), version=BUILD, **({'design_limited': True} if limited else {}))