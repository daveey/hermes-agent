"""Fixed-cardinality passive timings for one coalesced read, not its arguments.

A follower joins the leader's read_id; worker stages retain the leader request
identity even after its caller cancels. A missing leader trace is NOT coverage.
No worker result, key, callable name, exception text or query is recorded.
Phase spans are inclusive/nested, NOT exclusive costs. Only the first occurrence
of each fixed phase is observed per read (at most 2 * len(READ_PHASES) records).
CPU samples are cumulative on the emitting thread; subtract only matching TIDs.
Low CPU alone cannot distinguish GIL/scheduler/IO/lock wait. No serialization span.
"""
from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from time import thread_time_ns as thread_cpu_ns

from hermes_cli.web_request_stages import _request_trace

READ_PHASES = frozenset({
    'live_rows', 'live_build', 'live_project', 'shadow', 'shadow_build', 'shadow_project',
    'live_refresh_wait', 'live_refresh_held', 'shadow_refresh_wait', 'shadow_refresh_held',
    'sessions_db_open', 'sessions_list_query', 'sessions_count_query',
    'sessions_annotate_kanban', 'sessions_annotate_other',
})
_read_trace: ContextVar[ReadTrace | None] = ContextVar('shared_read_trace', default=None)


class ReadTrace:
    def __init__(self):
        self.state = _request_trace.get()
        self.read_id = uuid.uuid4().hex
        self.phases = set()

    def emit(self, stage, **extra):
        if self.state is not None:
            sink, fields = self.state
            sink.emit(stage, read_id=self.read_id, **fields, **extra)

    def worker_emit(self, stage, **extra):
        self.emit(stage, native_tid=threading.get_native_id(), thread_cpu_ns=thread_cpu_ns(), **extra)

    def join(self):
        state = _request_trace.get()
        if state is not None:
            sink, fields = state
            sink.emit("read_join", read_id=self.read_id, **fields)

    async def run(self, runner, function):
        if self.state is None:
            return await runner(function)

        def observed():
            token = _read_trace.set(self)
            try:
                self.worker_emit("read_worker_start")
                return function()
            finally:
                try:
                    self.worker_emit("read_worker_end")
                finally:
                    _read_trace.reset(token)

        self.emit("read_runner_submit")
        try:
            return await runner(observed)
        finally:
            self.emit("read_result")


class _Phase:
    def __init__(self, phase):
        if phase not in READ_PHASES:
            raise ValueError('unknown read phase')
        self.trace = _read_trace.get()
        self.phase = phase
        if self.trace is not None:
            if phase in self.trace.phases:
                self.trace = None
            else:
                self.trace.phases.add(phase)
                self.trace.worker_emit('read_phase_start', phase=phase)

    def end(self):
        if self.trace is not None:
            self.trace.worker_emit('read_phase_end', phase=self.phase)
            self.trace = None


@contextmanager
def read_phase(phase):
    """Observe a fixed synchronous phase within the actual coalesced worker."""
    span = _Phase(phase)
    try:
        yield
    finally:
        span.end()


@contextmanager
def read_refresh(lock, scope='live'):
    """Observe existing lock custody, without replacing its context manager.

    Wait-end/held-start are emitted AFTER acquire. Held-end is emitted AFTER
    release, also on an exception. Boundary rows exist while wait/held is live.
    Only live/shadow scopes are accepted; never pass keys or paths here.
    """
    if scope not in {'live', 'shadow'}:
        raise ValueError('unknown refresh scope')
    wait = _Phase(scope + '_refresh_wait')
    held = None
    try:
        with lock:
            wait.end()
            held = _Phase(scope + '_refresh_held')
            yield
    finally:
        wait.end()
        if held is not None:
            held.end()
