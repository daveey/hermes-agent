"""Explicit read-only retained-source inspection; never a runtime backend.

No writer, schema initialization, empty database, or missing-source fallback is
provided. Callers must name the retained auxiliary source and authenticate its
sealed custody before using the returned rows.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Callable, TypeVar

from persistence.core.errors import PermanentStoreError, StoreContention, StoreUnavailable

T = TypeVar('T')


def table_exists(conn, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


class RetainedCoordinationSource:
    def __init__(self, home: Path, *, read_only: bool = True) -> None:
        if not read_only:
            raise PermanentStoreError('Retained coordination sources are read-only')
        self.home = Path(home)
        self.path = self.home / 'aurora-coordination.db'
        self.read_only = True
        self._closed = False
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def read(self, fn: Callable, *, default: T, missing_table_default: bool = True,
             patience_s: float = 30.0) -> T:
        del default, missing_table_default
        with self._lock:
            if self._closed:
                raise StoreUnavailable('Retained coordination source is closed')
            try:
                connection = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True,
                                             timeout=max(0.1, float(patience_s)))
                try:
                    connection.row_factory = sqlite3.Row
                    connection.execute('BEGIN')
                    return fn(connection)
                finally:
                    connection.close()
            except sqlite3.OperationalError as exc:
                if 'locked' in str(exc).lower() or 'busy' in str(exc).lower():
                    raise StoreContention('Retained coordination source is busy') from exc
                raise StoreUnavailable('Retained coordination source is unavailable') from exc
            except sqlite3.Error as exc:
                raise PermanentStoreError('Invalid retained coordination source') from exc
