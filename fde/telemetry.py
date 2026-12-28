"""Request outcomes and service events for Application Insights, without text, names, identifiers or addresses."""

import logging
from time import time_ns

from opentelemetry._logs import LogRecord, SeverityNumber
from opentelemetry.sdk._logs import ReadWriteLogRecord
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags


IDS = RandomIdGenerator()
SCOPE = InstrumentationScope('fde.enterprise.service')
POLLED = '/api/chat/turns/{key}'
SEVERITY = {logging.INFO: SeverityNumber.INFO, logging.WARNING: SeverityNumber.WARN, logging.ERROR: SeverityNumber.ERROR}


class Requests:
    """Records API requests by route template. Successful progress checks and static files are skipped."""

    def __init__(self, app, processor, resource):
        self.app = app
        self.processor = processor
        self.resource = resource

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        started = time_ns()
        status = 499

        async def observed(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)

        try:
            await self.app(scope, receive, observed)
        except Exception as error:
            status = 500
            scope['fde.error'] = type(error).__name__
            raise
        finally:
            route = getattr(scope.get('route'), 'path', 'unmatched')
            if status >= 400 or route.startswith('/api/') and (scope['method'], route) != ('GET', POLLED):
                self.record(scope['method'], route, status, scope.get('fde.error'), started)

    def record(self, method, route, status, error, started):
        attributes = {'http.request.method': method, 'http.route': route, 'http.response.status_code': status}
        if error:
            attributes['error.type'] = error
        context = SpanContext(IDS.generate_trace_id(), IDS.generate_span_id(), False, TraceFlags(TraceFlags.SAMPLED))
        self.processor.on_end(ReadableSpan(name=f'{method} {route}', context=context, kind=SpanKind.SERVER, resource=self.resource,
            instrumentation_scope=SCOPE, attributes=attributes, start_time=started, end_time=time_ns(),
            status=Status(StatusCode.ERROR if status >= 500 else StatusCode.UNSET)))


class Events(logging.Handler):
    """Forwards the fixed service messages that already go to the App Service log."""

    def __init__(self, processor, resource):
        super().__init__(logging.INFO)
        self.processor = processor
        self.resource = resource

    def emit(self, record):
        try:
            moment = int(record.created * 1e9)
            self.processor.on_emit(ReadWriteLogRecord(LogRecord(timestamp=moment, observed_timestamp=moment, body=record.getMessage(),
                severity_text=record.levelname, severity_number=SEVERITY.get(record.levelno, SeverityNumber.INFO)),
                resource=self.resource, instrumentation_scope=SCOPE))
        except Exception:
            self.handleError(record)


def start(stack, role, events, app=None):
    from azure.monitor.opentelemetry.exporter import AzureMonitorLogExporter, AzureMonitorTraceExporter
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource({'service.name': 'fde-enterprise-' + role})
    logs = BatchLogRecordProcessor(AzureMonitorLogExporter(disable_offline_storage=True))
    stack.callback(logs.shutdown)
    handler = Events(logs, resource)
    events.addHandler(handler)
    stack.callback(events.removeHandler, handler)
    if app is not None:
        provider = TracerProvider(resource=resource, shutdown_on_exit=False)
        spans = BatchSpanProcessor(AzureMonitorTraceExporter(tracer_provider=provider, disable_offline_storage=True))
        stack.callback(spans.shutdown)
        app.add_middleware(Requests, processor=spans, resource=resource)
