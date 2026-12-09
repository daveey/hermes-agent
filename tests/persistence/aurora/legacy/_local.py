"""Host-local coordination, not a conversation cache.

The legacy auxiliary file and namespace schema are retained. Every operation
owns its SQLite connection; no sessions table or foreign key is ever created.
Remote session repositories never open this file, including on HTTP failure.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Sequence, TypeVar

from persistence.core.errors import FenceStale, PermanentStoreError, PersistenceError, StaleFenceKind, StoreContention, StoreUnavailable
from persistence.housekeeping.state_meta import StateMetaEntry

__all__ = [
    "AuroraStateMeta",
    "LocalCoordination",
    "ensure_routing_table",
    "ensure_runtime_epoch_table",
    "ensure_state_meta_table",
    "table_columns",
    "table_exists",
]

_T = TypeVar("_T")


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,),
    ).fetchone() is not None


def table_columns(conn: sqlite3.Connection, table: str) -> frozenset[str]:
    return frozenset(row[1] for row in conn.execute(f"PRAGMA table_info('{table}')"))


def ensure_state_meta_table(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS state_meta (key TEXT PRIMARY KEY, value TEXT)")


def ensure_runtime_epoch_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS runtime_epoch ("
        "singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
        "epoch INTEGER NOT NULL CHECK (epoch > 0), "
        "instance_id TEXT NOT NULL)"
    )


def ensure_routing_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gateway_routing ("
        "scope TEXT NOT NULL DEFAULT '', "
        "session_key TEXT NOT NULL, "
        "entry_json TEXT NOT NULL, "
        "updated_at REAL NOT NULL, "
        "PRIMARY KEY (scope, session_key))"
    )


def _translate_sqlite_error(exc: sqlite3.Error) -> PersistenceError:
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            return StoreContention("aurora local coordination is busy")
        return StoreUnavailable("aurora local coordination cannot be opened or queried")
    return PermanentStoreError("aurora local coordination failed")


def _is_missing_schema_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "no such table" in msg or "no such column" in msg


class _LocalHolderAdapter:
    """Minimal holder surface over ``LocalCoordination`` for reusing FK-free SQLite repos/mixins."""

    def __init__(self, local: LocalCoordination) -> None:
        self._local = local

    @property
    def db_path(self) -> Path:
        return self._local.path

    @property
    def _lock(self) -> threading.RLock:
        return self._local._lock

    def _execute_write(self, fn: Callable[[sqlite3.Connection], _T], *, patience_s: Optional[float] = None) -> _T:
        return self._local.write(fn, patience_s=30.0 if patience_s is None else float(patience_s))

    def _write_sql(self, sql: str, params: Any = (), *, many: bool = False) -> None:
        def _do(conn: sqlite3.Connection) -> None:
            if many:
                conn.executemany(sql, params)
            else:
                conn.execute(sql, params)
        self._local.write(_do)

    def _write_rowcount(self, sql: str, params: Any = ()) -> int:
        return self._local.write(lambda conn: conn.execute(sql, params).rowcount)

    @contextmanager
    def _read_ctx(self) -> Iterator[sqlite3.Connection]:
        with self._read_ctx_with_timeout(30.0) as conn:
            yield conn

    @contextmanager
    def _read_ctx_with_timeout(self, timeout: float) -> Iterator[sqlite3.Connection]:
        with self._local.read_connection(patience_s=timeout) as conn:
            yield conn

    def _read_one(self, sql: str, params: Sequence[Any] = ()) -> Any:
        return self._local.read(lambda conn: conn.execute(sql, params).fetchone(), default=None)

    def _read_all(self, sql: str, params: Sequence[Any] = ()) -> list[Any]:
        return self._local.read(lambda conn: conn.execute(sql, params).fetchall(), default=[])


class _LocalStoreAdapter:
    """Minimal store surface over ``LocalCoordination`` for ``HostedFiles`` and SQLite hosted-room repos."""

    def __init__(self, local: LocalCoordination) -> None:
        self._local = local
        self._holder = _LocalHolderAdapter(local)

    @property
    def store_path(self) -> Path:
        return self._local.path

    @property
    def read_only(self) -> bool:
        return self._local.read_only

    def require_open(self) -> None:
        self._local.ensure_open()

    def holder(self, *, reacquire: bool = True) -> _LocalHolderAdapter:
        del reacquire
        self._local.ensure_open()
        return self._holder


from persistence.migrations.retained_coordination import RetainedCoordinationSource


class LocalCoordination(RetainedCoordinationSource):
    def __init__(self, home: Path, *, read_only: bool) -> None:
        self.home = Path(home)
        self.path = self.home / "aurora-coordination.db"
        self.read_only = read_only
        self._closed = False
        self._lock = threading.RLock()
        self._adapter: Optional[_LocalStoreAdapter] = None

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def ensure_open(self) -> None:
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora local coordination is closed")

    def ensure_writable(self) -> None:
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora local coordination is closed")
            if self.read_only:
                raise PermanentStoreError("aurora store handle is read-only")

    def store_adapter(self) -> _LocalStoreAdapter:
        with self._lock:
            if self._adapter is None:
                self._adapter = _LocalStoreAdapter(self)
            return self._adapter

    def check_epoch(self, conn: sqlite3.Connection, epoch: int, *, write: bool = True) -> None:
        """Monotonic host-local authority epoch fence.

        Accepts positive integers >= the highest observed epoch (advancing on write when a newer
        control-plane epoch arrives) and rejects non-integers, non-positive values, or superseded
        epochs with ``FenceStale``.
        """
        if type(epoch) is not int or epoch < 1:
            raise FenceStale(StaleFenceKind.STALE_EPOCH, "runtime_epoch", "singleton")
        if write:
            ensure_runtime_epoch_table(conn)
            row = conn.execute("SELECT epoch FROM runtime_epoch WHERE singleton=1").fetchone()
            current = int(row[0]) if row is not None else None
            if current is not None and epoch < current:
                raise FenceStale(StaleFenceKind.STALE_EPOCH, "runtime_epoch", "singleton")
            if current is None or epoch > current:
                conn.execute(
                    "INSERT INTO runtime_epoch(singleton, epoch, instance_id) VALUES (1, ?, 'aurora-local') "
                    "ON CONFLICT(singleton) DO UPDATE SET epoch=excluded.epoch",
                    (epoch,),
                )
        elif table_exists(conn, "runtime_epoch"):
            row = conn.execute("SELECT epoch FROM runtime_epoch WHERE singleton=1").fetchone()
            if row is not None and epoch < int(row[0]):
                raise FenceStale(StaleFenceKind.STALE_EPOCH, "runtime_epoch", "singleton")

    def write(
        self,
        fn: Callable[[sqlite3.Connection], _T],
        *,
        setup: Callable[[sqlite3.Connection], None] | None = None,
        patience_s: float = 30.0,
    ) -> _T:
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora local coordination is closed")
            if self.read_only:
                raise PermanentStoreError("aurora store handle is read-only")
            connection: Optional[sqlite3.Connection] = None
            try:
                from hermes_constants import mkdir_under_hermes_home

                mkdir_under_hermes_home(self.path.parent)
                connection = sqlite3.connect(self.path, timeout=max(0.1, float(patience_s)))
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("BEGIN IMMEDIATE")
                if setup is not None:
                    setup(connection)
                result = fn(connection)
                connection.commit()
                return result
            except PersistenceError:
                if connection is not None and connection.in_transaction:
                    connection.rollback()
                raise
            except sqlite3.Error as exc:
                if connection is not None and connection.in_transaction:
                    connection.rollback()
                raise _translate_sqlite_error(exc) from exc
            except Exception:
                if connection is not None and connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                if connection is not None:
                    connection.close()

    def read(
        self,
        fn: Callable[[sqlite3.Connection], _T],
        *,
        default: _T,
        missing_table_default: bool = True,
        patience_s: float = 30.0,
    ) -> _T:
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora local coordination is closed")
            if not self.path.exists():
                return default
            connection: Optional[sqlite3.Connection] = None
            try:
                connection = sqlite3.connect(
                    self.path.as_uri() + "?mode=ro", uri=True, timeout=max(0.1, float(patience_s)),
                )
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN")
                return fn(connection)
            except PersistenceError:
                raise
            except sqlite3.OperationalError as exc:
                if missing_table_default and _is_missing_schema_error(exc):
                    return default
                raise _translate_sqlite_error(exc) from exc
            except sqlite3.Error as exc:
                raise _translate_sqlite_error(exc) from exc
            finally:
                if connection is not None:
                    connection.close()

    @contextmanager
    def read_connection(self, *, patience_s: float = 30.0) -> Iterator[sqlite3.Connection]:
        """Yield a read-only SQLite connection to an existing coordination DB (or an in-memory empty
        DB when the file has not yet been created so reads never create files on disk)."""
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora local coordination is closed")
            connection: Optional[sqlite3.Connection] = None
            try:
                if self.path.exists():
                    connection = sqlite3.connect(
                        self.path.as_uri() + "?mode=ro", uri=True, timeout=max(0.1, float(patience_s)),
                    )
                else:
                    connection = sqlite3.connect(":memory:")
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN")
                yield connection
            except PersistenceError:
                raise
            except sqlite3.Error as exc:
                raise _translate_sqlite_error(exc) from exc
            finally:
                if connection is not None:
                    connection.close()

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        with self._lock:
            if self._closed:
                raise StoreUnavailable("aurora local coordination is closed")
            if write and self.read_only:
                raise PermanentStoreError("aurora store handle is read-only")
            if not write and not self.path.exists():
                yield None
                return
            connection = None
            try:
                if write:
                    from hermes_constants import mkdir_under_hermes_home

                    mkdir_under_hermes_home(self.path.parent)
                    connection = sqlite3.connect(self.path, timeout=30)
                    connection.execute("PRAGMA journal_mode = WAL")
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute("CREATE TABLE IF NOT EXISTS coordination ("
                                       "namespace TEXT, key TEXT, value TEXT NOT NULL, PRIMARY KEY(namespace,key))")
                else:
                    connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=30)
                    connection.execute("BEGIN")
                yield connection
                if write:
                    connection.commit()
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    raise StoreContention("aurora local coordination is busy") from exc
                raise StoreUnavailable("aurora local coordination cannot be opened or queried") from exc
            except sqlite3.DatabaseError as exc:
                raise PermanentStoreError("aurora local coordination failed") from exc
            finally:
                if connection is not None:
                    connection.close()


class AuroraStateMeta:
    def __init__(self, local: LocalCoordination) -> None:
        self._local = local

    @staticmethod
    def _key(key: str) -> None:
        if not key:
            raise ValueError("state_meta key must be non-empty")

    @staticmethod
    def _value(raw: str) -> str:
        try:
            value = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise PermanentStoreError("aurora state_meta value is not valid JSON") from exc
        if not isinstance(value, str):
            raise PermanentStoreError("aurora state_meta value is not a string")
        return value

    def get(self, key: str) -> str | None:
        self._key(key)
        with self._local.transaction() as conn:
            if conn is None:
                return None
            try:
                row = conn.execute(
                    "SELECT value FROM coordination WHERE namespace='state_meta' AND key=?", (key,),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if _is_missing_schema_error(exc):
                    return None
                raise
            return None if row is None else self._value(row[0])

    def set(self, key: str, value: str) -> None:
        self._key(key)
        with self._local.transaction(write=True) as conn:
            assert conn is not None
            conn.execute("INSERT INTO coordination VALUES('state_meta',?,?) "
                         "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def replace(self, key: str, expected: str, value: str) -> bool:
        self._key(key)
        with self._local.transaction(write=True) as conn:
            assert conn is not None
            row = conn.execute("SELECT value FROM coordination WHERE namespace='state_meta' AND key=?",
                               (key,)).fetchone()
            if row is None or self._value(row[0]) != expected:
                return False
            conn.execute("UPDATE coordination SET value=? WHERE namespace='state_meta' AND key=?",
                         (json.dumps(value), key))
            return True

    def list_prefix(self, prefix: str) -> tuple[StateMetaEntry, ...]:
        self._key(prefix)
        pattern = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self._local.transaction() as conn:
            if conn is None:
                return ()
            try:
                rows = conn.execute(
                    "SELECT key,value FROM coordination WHERE namespace='state_meta' "
                    "AND key LIKE ? ESCAPE '\\' ORDER BY rowid", (pattern,),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if _is_missing_schema_error(exc):
                    return ()
                raise
            return tuple(StateMetaEntry(key, self._value(raw)) for key, raw in rows)
