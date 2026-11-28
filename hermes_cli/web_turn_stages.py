"""Optional conversational trace observation; never model input or authority.

The gateway binds this context to one durable admission. Executor context copies
share its first-stage latch; a late callback after the admission ends is ignored.
The bounded request-stage journal owns IO, so no plugin is required by core.
"""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
import re
import logging
import socket
import threading
import time
import uuid

from hermes_cli.web_request_stages import journal

_trace: ContextVar[TurnTrace | None] = ContextVar('conversational_turn_trace', default=None)


def admit_trace(params):
    """Validate optional opaque IDs, preserving payload identity for exact retries."""
    if 'latency_trace' not in params:
        return {}
    value = params['latency_trace']
    if not isinstance(value, dict) or set(value) != {'trace_id', 'root_span_id'}:
        raise ValueError('invalid latency trace')
    for key, size in (('trace_id', 32), ('root_span_id', 16)):
        item = value[key]
        if not isinstance(item, str) or not re.fullmatch('[a-f0-9]{'+str(size)+'}', item) or not item.strip('0'):
            raise ValueError('invalid latency trace')
    return {'latency_trace': dict(value)}


class TurnTrace:
    def __init__(self, ids, session_id=None, profile=None):
        self.ids = ids
        self.attrs = {k: v for k, v in {'session': session_id, 'profile': profile}.items()
                      if isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}', v)}
        self.lock = threading.Lock()
        self.seen = set()
        self.closed = False

    def mark(self, name):
        if name not in ('hub_accepted', 'model_admitted', 'first_token'):
            return
        with self.lock:
            if self.closed or name in self.seen:
                return
            self.seen.add(name)
            at = time.time_ns()
        try:
            host = re.sub(r'[^A-Za-z0-9_.:-]', '-', socket.gethostname())[:100].lstrip('.:-') or 'unknown'
            span_id = uuid.uuid4().hex[:16]
            journal().emit('turn.'+name, metric='turn.'+name,
                           id=self.ids['trace_id']+':'+name, trace_id=self.ids['trace_id'],
                           span_id=span_id, parent_span_id=self.ids['root_span_id'],
                           start=at/1e9, dur_ms=0, start_time_unix_nano=str(at),
                           end_time_unix_nano=str(at), service_name='hermes-gateway',
                           host=host, gateway=host, attrs=self.attrs)
        except Exception:
            logging.getLogger(__name__).debug('Turn telemetry observation failed', exc_info=True)

    def close(self):
        with self.lock:
            self.closed = True

    def wire(self):
        return {'trace_id': self.ids['trace_id'], 'root_span_id': self.ids['root_span_id']}


def current():
    return _trace.get()


def mark(name):
    trace = current()
    if trace is not None:
        trace.mark(name)


def first_text(text):
    if isinstance(text, str) and text.strip():
        mark('first_token')


def accepted(ids, session_id=None, profile=None):
    if ids:
        TurnTrace(ids, session_id, profile).mark('hub_accepted')


@contextmanager
def turn_scope(ids, session_id=None, profile=None):
    trace = TurnTrace(ids, session_id, profile) if ids else None
    token = _trace.set(trace)
    try:
        yield trace
    finally:
        if trace is not None:
            trace.close()
        _trace.reset(token)
