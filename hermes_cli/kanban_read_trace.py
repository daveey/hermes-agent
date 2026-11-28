"""Opt-in counts BEGIN-origin evidence, with one condition-driven diagnostic thread.

No SQL, paths, source text, frames or connections reach the monitor. A warning
means still registered at sample, not verified SQLite activity; a slow logger must never delay COMMIT.
Other readers and capacity loss mean silence cannot exclude a WAL pin.
"""
from __future__ import annotations

import contextlib
import logging
import os
import sys
import threading
import time

_log = logging.getLogger(__name__)
_AFTER_S = 10.0
_CAPACITY = 64
_condition = threading.Condition()
_pending: dict[object, tuple[float, tuple]] = {}
_worker: threading.Thread | None = None
_dropped = 0
_unavailable = 0


def _origin() -> tuple[tuple[str, int, str], ...]:
    frame = sys._getframe(2)
    rows = []
    try:
        while frame is not None and len(rows) < 16:
            rows.append((os.path.basename(frame.f_code.co_filename), frame.f_lineno, frame.f_code.co_name))
            frame = frame.f_back
    finally:
        del frame
    return tuple(rows)


def _warn(message, *args):
    try:
        _log.warning(message, *args)
    except Exception:  # health: allow BLE001 -- a broken diagnostic handler must not kill the monitor
        return


def _sample():
    """Called with the condition held; detach expired records before logging."""
    now = time.monotonic()
    due = [(key, started, info) for key, (started, info) in _pending.items() if now - started >= _AFTER_S]
    for key, _, _ in due:
        del _pending[key]
    return now, due


def _monitor() -> None:
    reported = (0, 0)
    while True:
        with _condition:
            now, due = _sample()
            losses = (_dropped, _unavailable)
            if not due and losses == reported:
                delay = max(0, min(start + _AFTER_S for start, _ in _pending.values()) - now) if _pending else None
                _condition.wait(delay)
                continue
        # Never hold the registry lock across user-installed logging handlers.
        if losses != reported:
            _warn('BEGIN read trace coverage loss dropped=%s unavailable=%s capacity=64', *losses)
            reported = losses
        for _, started, info in due:
            _warn('BEGIN read held registered_at_sample=true elapsed_s=%.3f pid=%s native_tid=%s '
                  'thread=%s connection=%s source=%s origin=%s', now - started, *info)


def _arm(token: object, conn, source: str) -> None:
    global _worker, _dropped, _unavailable
    try:
        info = (os.getpid(), threading.get_native_id(), threading.current_thread().name,
                hex(id(conn)), source, _origin())
        started = time.monotonic()
        with _condition:
            if _worker is None:
                _worker = threading.Thread(target=_monitor, name='kanban-read-trace', daemon=True)  # health: allow HX012 -- only detached metadata; no profile access or inherited context retention
                try:
                    _worker.start()
                except Exception:
                    _worker = None
                    raise
            if len(_pending) >= _CAPACITY:
                _dropped += 1
            else:
                _pending[token] = (started, info)
            _condition.notify()
    except BaseException as exc:  # health: allow BLE001 -- count observer failure; preserve cancellation after caller COMMIT
        with _condition:
            _unavailable += 1
            _condition.notify()
        if not isinstance(exc, Exception):
            raise


def _disarm(token: object) -> None:
    with _condition:
        _pending.pop(token, None)
        _condition.notify()


@contextlib.contextmanager
def transaction(conn, *, source: str):
    """Original BEGIN/finally-COMMIT, including cancellation during observer setup.

    Caller still owns close. An interrupted Thread.start is not retried in this
    process: Python may already have created the daemon. Never create a duplicate.
    """
    conn.execute('BEGIN')
    token = None
    try:
        if os.environ.get('HERMES_KANBAN_READ_TRACE') == '1':  # health: allow HX002 -- operator-mandated temporary process diagnostic; not user behavior/config
            token = object()
            _arm(token, conn, source)
        yield
    finally:
        try:
            conn.execute('COMMIT')
        finally:
            if token is not None:
                _disarm(token)
