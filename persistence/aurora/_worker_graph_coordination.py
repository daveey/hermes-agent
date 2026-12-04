"""Explicit graph-only callback adapter; never selected by backend assembly.

The caller supplies an already scoped remote. There is no local path, persistent
store facade or contextmanager: an entire closure owns one four-domain CAS.
Only a proven revision conflict can cause that closure to be evaluated again;
callbacks must not perform external effects (including session HTTP requests).
"""
from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from typing import TypeVar

from ..core.errors import PermanentStoreError, StoreUnavailable
from . import _worker_graph as graph
from ._local import LocalCoordination

_T = TypeVar('_T')


def _detached(value: object) -> None:
    if isinstance(value, (sqlite3.Connection, sqlite3.Cursor)):
        raise PermanentStoreError('worker graph callback returned a connection or cursor')
    if is_dataclass(value) and not isinstance(value, type):
        for field in fields(value):
            _detached(getattr(value, field.name))
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _detached(key)
            _detached(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _detached(item)
    elif not isinstance(value, (str, int, float, bool, type(None), sqlite3.Row)):
        raise PermanentStoreError('worker graph callback returned an unsupported result')


class WorkerGraphCoordination:
    """Lifecycle/epoch and read/write boundary, NOT a LocalCoordination store.

    All thirteen supported tables already exist before setup. Setup may only
    issue CREATE TABLE IF NOT EXISTS for those hydrated tables; it cannot write
    data or expand the domain. Unsupported reads refuse, regardless of default.
    """

    # Reuse the exact fence, with no LocalCoordination instance or physical file.
    check_epoch = LocalCoordination.check_epoch

    def __init__(self, remote: graph.Remote, *, read_only: bool) -> None:
        self._remote = remote
        self.read_only = read_only
        self._closed = False
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def ensure_open(self) -> None:
        if self._closed:
            raise StoreUnavailable('Aurora worker graph handle is closed')

    def ensure_writable(self) -> None:
        self.ensure_open()
        if self.read_only:
            raise PermanentStoreError('aurora store handle is read-only')

    def write(
        self, fn: Callable[[sqlite3.Connection], _T], *,
        setup: Callable[[sqlite3.Connection], None] | None = None,
        patience_s: float = 30.0,
    ) -> _T:
        # Remote transport owns deadlines; this is only signature compatibility,
        # never permission to retry an unknown outcome on a local SQLite file.
        del patience_s
        with self._lock:
            self.ensure_writable()

            def evaluate(conn: sqlite3.Connection) -> _T:
                if setup is not None:
                    conn.setup_only = True
                    try:
                        setup(conn)
                    finally:
                        conn.setup_only = False
                result = fn(conn)
                _detached(result)
                self.ensure_writable()
                return result

            return graph.transition(self._remote, evaluate, write=True)

    def read(
        self, fn: Callable[[sqlite3.Connection], _T], *, default: _T,
        missing_table_default: bool = True, patience_s: float = 30.0,
    ) -> _T:
        del default, missing_table_default, patience_s
        with self._lock:
            self.ensure_open()

            def evaluate(conn: sqlite3.Connection) -> _T:
                result = fn(conn)
                _detached(result)
                self.ensure_open()
                return result

            return graph.transition(self._remote, evaluate, write=False)
