"""Bounded threshold-tail request traces. No SQL text, inputs or credentials.

Selection is local to each service. Queue/span caps intentionally drop telemetry
under overload instead of blocking application work. HTTP runs only on one daemon
thread, never on an application/request thread or asyncio event loop.
"""
from __future__ import annotations

import contextvars
import http.client
import queue
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

_PARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})\Z")
CURRENT: contextvars.ContextVar = contextvars.ContextVar('http_trace', default=None)
MAX_SPANS = 128


def parse_parent(value):
    match = _PARENT.fullmatch(value or '')
    if match and int(match[1], 16) and int(match[2], 16):
        return match[1], match[2]
    return secrets.token_hex(16), ''


def selected(duration, status, trace_id):
    return duration > 1.0 or status >= 500 or int(trace_id[-8:], 16) % 100 == 0


def span(trace_id, span_id, parent_id, name, start, end, *, kind=1, status=200):
    result = {'traceId': trace_id, 'spanId': span_id, 'name': name,
              'kind': kind, 'startTimeUnixNano': str(start),
              'endTimeUnixNano': str(end), 'status': {'code': 2 if status >= 500 else 1}}
    if parent_id:
        result['parentSpanId'] = parent_id
    return result


@dataclass
class RequestTrace:
    trace_id: str
    parent_id: str
    span_id: str = field(default_factory=lambda: secrets.token_hex(8))
    start_ns: int = field(default_factory=time.time_ns)
    start_clock: float = field(default_factory=time.perf_counter)
    spans: list = field(default_factory=list)
    phases: list = field(default_factory=list)
    finished: bool = False

    def child(self, name, seconds, *, failed=False):
        if not self.finished and len(self.spans) < MAX_SPANS:
            end = time.time_ns()
            self.spans.append(span(self.trace_id, secrets.token_hex(8), self.span_id,
                                   name, end - int(seconds * 1e9), end,
                                   kind=3, status=500 if failed else 200))


def traceparent():
    current = CURRENT.get()
    if current is None or current.finished:
        return None
    # Do not head-drop downstream slow traces based on the baseline decision.
    return f'00-{current.trace_id}-{current.span_id}-01'


class Exporter:
    def __init__(self, service='hermes-always-on-backend', endpoint='', *, capacity=64):
        self.service = service
        self.endpoint = endpoint
        self.queue = queue.Queue(maxsize=capacity)
        self.thread = None
        self.lock = threading.Lock()
        self.closed = False
        self.selected = self.dropped = self.exported = self.errors = 0

    def submit(self, spans):
        if not self.endpoint or self.closed:
            return
        self.selected += 1
        try:
            self.queue.put_nowait(spans)
        except queue.Full:
            self.dropped += 1
            return
        # Only daemon-thread creation, no sockets or encoding on the caller.
        with self.lock:
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, daemon=True,
                                               name='http-trace-export')
                self.thread.start()

    def close(self):
        # Shutdown never joins or performs I/O on an event-loop/request thread.
        # The daemon exits after the in-flight local export or an idle poll.
        self.closed = True

    def _run(self):
        while True:
            try:
                spans = self.queue.get(timeout=0.25)
            except queue.Empty:
                with self.lock:
                    if self.queue.empty():
                        self.thread = None
                        return
                continue
            try:
                if self.closed:
                    self.dropped += 1
                    continue
                from .trace_wire import encode
                from .trace_transport import post
                post(self.endpoint, encode(self.service, spans))
                self.exported += 1
            except (OSError, ValueError, http.client.HTTPException):
                # Truncated/malformed collector replies are telemetry loss only.
                self.errors += 1
            finally:
                self.queue.task_done()


class TraceMiddleware:
    def __init__(self, app, *, exporter=None, phases=None):
        self.app, self.exporter, self.phases = app, exporter, phases

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        raw_parent = next((v for k, v in scope.get('headers', [])
                           if k.lower() == b'traceparent'), b'')
        try:
            header = raw_parent.decode('ascii')
        except UnicodeDecodeError:
            header = ''
        state = RequestTrace(*parse_parent(header))
        token = CURRENT.set(state)
        recorded = False
        response_status = 500

        def finish(status):
            nonlocal recorded
            if recorded:
                return
            recorded = True
            from .http_metrics import normalized_route
            route = normalized_route(scope.get('path', '')) or '__other__'
            if self.phases:
                for name, elapsed in state.phases:
                    self.phases.record(name, route, elapsed)
            state.finished = True
            duration = time.perf_counter() - state.start_clock
            if selected(duration, status, state.trace_id):
                root = span(state.trace_id, state.span_id, state.parent_id,
                            f'{scope.get("method") if scope.get("method") in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} else "OTHER"} {route}', state.start_ns,
                            time.time_ns(), kind=2, status=status)
                root['attributes'] = [{'key': 'http.response.status_code',
                                       'value': {'intValue': str(status)}}]
                exporter = self.exporter or getattr(scope.get('app').state, 'request_trace_exporter', None)
                if exporter is not None:
                    exporter.submit([root, *state.spans])

        async def observed_send(message):
            nonlocal response_status
            if message['type'] == 'http.response.start':
                response_status = message['status']
            await send(message)
            if message['type'] == 'http.response.body' and not message.get('more_body', False):
                finish(response_status)
        try:
            return await self.app(scope, receive, observed_send)
        except BaseException:
            finish(500)
            raise
        finally:
            finish(response_status)
            CURRENT.reset(token)


def phase(name, seconds):
    current = CURRENT.get()
    if current is not None and not current.finished:
        # Aggregate per request instead of unbounded observation lists.
        for index, (key, value) in enumerate(current.phases):
            if key == name:
                current.phases[index] = (key, value + seconds)
                break
        else:
            current.phases.append((name, seconds))