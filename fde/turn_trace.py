"""Explicit Enterprise question and final answer spans, independent of automatic instrumentation."""

import json
import re
from time import time_ns

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags


NAME = 'fde-enterprise-gateway'
IDS = RandomIdGenerator()
RESOURCE = Resource({'service.name': NAME})
SCOPE = InstrumentationScope('fde.enterprise.turns')
FAILURE_MESSAGES = {
    'article_unavailable': 'A linked public article could not be read.',
    'image_analysis_failed': 'The original image could not be analyzed. No OCR-only answer was substituted.',
    'image_question_too_large': 'Select smaller libraries with at most 10 images and 32 MiB of images in total.',
    'public_research_failed': 'The hosted agent could not return verified public sources. No partial answer was released.',
    'citation_not_verified': 'A quoted passage did not match its citation. No answer was released.',
    'insufficient_evidence': 'The passages found did not support an answer. Try a more specific question or a different source.',
    'answer_model_unavailable': 'The answer model could not complete the response. Try again shortly.',
    'answer_timeout': 'The request timed out. Try again with a narrower question.',
    'search_failed': 'A selected source could not be searched or its evidence could not be verified.',
    'learn_failed': 'Microsoft Learn could not be verified.',
    'graph_evidence_unavailable': 'The graph evidence could not be verified.',
    'answer_unavailable': 'Could not verify all selected evidence.',
}


def message(role, text):
    part = {'type': 'text', 'content': text}
    record = {'role': role, 'parts': [part]}
    if role == 'assistant':
        record['finish_reason'] = 'stop'
    encoded = json.dumps([record], ensure_ascii=False)
    while len(encoded.encode()) > 8100:
        part['content'] = part['content'][:int(len(part['content']) * .85)] + ' [truncated]'
        encoded = json.dumps([record], ensure_ascii=False)
    return encoded


def message_fields(direction, role, text):
    text = safe_text(text)
    encoded = message(role, text)
    fields = {f'gen_ai.{direction}.messages': encoded}
    if json.loads(encoded)[0]['parts'][0]['content'] != text:
        parts = [text[offset:offset+1900] for offset in range(0, len(text), 1900)]
        fields[f'fde.{direction}.parts'] = len(parts)
        fields.update({f'fde.{direction}.part.{index:03}': value for index, value in enumerate(parts, 1)})
    return fields


def safe_text(text):
    text = re.sub(r'(?i)data:image/[^;,\s]+;base64,[a-z0-9+/=]+', '[image omitted]', text)
    text = re.sub(r'(?i)\bbearer\s+\S+|\b(?:password|api[_-]?key|token|secret|sig)\s*[:=]\s*\S+', '[redacted]', text)
    return re.sub(r'-----BEGIN [^-]+-----[\s\S]*?(?:-----END [^-]+-----|\Z)', '[redacted]', text)


class TurnTrace:
    def __init__(self, processor, *, text=True):
        self.processor = processor
        self.text = text
        self.started = time_ns()
        self.context = SpanContext(IDS.generate_trace_id(), IDS.generate_span_id(), False, TraceFlags(TraceFlags.SAMPLED))

    @property
    def traceparent(self):
        return f'00-{self.context.trace_id:032x}-{self.context.span_id:016x}-01'

    def finish(self, turn):
        result = turn.result
        failed = turn.status == 'failed'
        if failed:
            reason = next((item['reason'] for item in result.get('failed', [])), None)
            if reason not in FAILURE_MESSAGES:
                return
        elif turn.status != 'answered' or result.get('failed'):
            return
        question = turn.question
        if turn.public_research_question and turn.public_research_question != question:
            question += '\n\nPublic question: ' + turn.public_research_question
        answer = FAILURE_MESSAGES[reason] if failed else result.get('report') or '\n\n'.join(
            ('Interpretation: ' if result['citations'][item['citation'] - 1]['generated'] else '')
            + item['text'] + f" [{item['citation']}]" for item in result['claims'])
        if not answer:
            answer = 'No matching evidence'
        messages = {**message_fields('input', 'user', question), **message_fields('output', 'assistant', answer)} if self.text else {}
        attributes = {'gen_ai.agent.name': NAME, 'gen_ai.agent.id': NAME, 'gen_ai.operation.name': 'invoke_agent',
                      **messages, 'fde.retrieval': result.get('retrieval', 'library'), 'http.request.method': 'POST',
                      'http.response.status_code': 500 if failed else 200}
        if failed:
            attributes['fde.failure_reason'] = reason
        stages = result.get('stages', {})
        incomplete = stages.get('delivery') == 'partial'
        if incomplete:
            attributes['fde.outcome'] = 'incomplete'
        for key in ('research', 'research_tools', 'repair', 'report', 'diagrams', 'cited_passages', 'failed', 'cause', 'delivery'):
            if key in stages:
                attributes['fde.' + key] = stages[key]
        self.processor.on_end(ReadableSpan(name='invoke_agent ' + NAME, context=self.context, kind=SpanKind.SERVER,
            resource=RESOURCE, instrumentation_scope=SCOPE, attributes=attributes, start_time=self.started,
            end_time=time_ns(), status=Status(StatusCode.ERROR if failed or incomplete else StatusCode.OK)))
        return f'{self.context.trace_id:032x}'


def turn_recorder(stack, *, text=True):
    from functools import partial
    from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=RESOURCE, shutdown_on_exit=False)
    exporter = AzureMonitorTraceExporter(tracer_provider=provider, disable_offline_storage=True)
    processor = BatchSpanProcessor(exporter, schedule_delay_millis=1000)
    stack.callback(processor.shutdown)
    return partial(TurnTrace, processor, text=text)