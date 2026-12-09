"""Explicit offline SQLite source connections for retained backup/migration tools.

Runtime raw-file guards live in hermes_cli.sqlite_safe_read and never import an
engine. Only explicit source-inspection tools and tests import this module.
"""
from __future__ import annotations

import logging
import os
import secrets
import sqlite3
import sys
from pathlib import Path
from typing import Optional

from hermes_cli import sqlite_safe_read as registry

logger = logging.getLogger(__name__)

_RELEASE_FUNCTION = f"_hermes_release_{secrets.token_hex(8)}"



def _canonical_db_path(conn: sqlite3.Connection) -> Optional[str]:
    """The on-disk path of ``main`` as SQLite reports it (immune to ``file:`` URIs, relative paths,
    symlinks). ``None`` for in-memory/unnamed databases, which cannot be byte-probed."""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return None
    if not row or len(row) < 3 or not row[2]:
        return None
    return registry._key(row[2])



class _ReleaseOnClose:
    """Registered as a SQL function on each tracked connection, so SQLite holds the only reference.
    SQLite frees a connection's functions after it has closed the database files (btrees first,
    then the function table, in ``sqlite3LeaveMutexAndCloseZombie``; not an API promise, which
    the tests pin), so this object is released only once the descriptors are gone: after ``close()``, or when pysqlite closes a
    connection collected without it, on any thread (#149291). It only queues its key."""

    __slots__ = ("armed", "key")

    def __init__(self, key: str) -> None:
        self.key = key
        self.armed = False

    def __call__(self) -> None:
        return None

    def __del__(self) -> None:
        if self.armed and registry._released is not None:  # None only during interpreter teardown
            registry._released.append(self.key)



class _TrackingMixin:
    """Untrack-on-close behaviour, mixable into any Connection subclass.

    The real ``close()`` and the unregister happen together under ``registry._live_lock`` so a concurrent
    probe can never observe "no live connection" while this descriptor is still open. Unregister
    runs only after the files are closed, through :class:`_ReleaseOnClose`: a failing close (e.g.
    cross-thread ProgrammingError) keeps the entry while the FD stays open (#75629).
    """

    _hermes_tracked_path: str | None = None

    def close(self) -> None:  # type: ignore[misc]
        with registry._live_lock:
            super().close()  # type: ignore[misc]
            self._hermes_tracked_path = None
            registry._apply_releases()



class TrackedConnection(_TrackingMixin, sqlite3.Connection):
    """A ``sqlite3.Connection`` that untracks its path exactly once on close (callers close in many
    places, some via ``contextlib.closing``, so counting closes by hand is unreliable)."""



_tracked_factory_cache: dict[type, type] = {}



def _tracking_factory(factory: type) -> type:
    """Return *factory* augmented with untrack-on-close. Callers legitimately pass their own
    ``Connection`` subclasses (tests simulate FTS5-less or pragma-failing runtimes); leaving them
    untracked would quietly unguard the database, so the tracking ``close()`` is mixed in."""
    if factory is sqlite3.Connection:
        return TrackedConnection
    if issubclass(factory, _TrackingMixin):
        return factory
    cached = _tracked_factory_cache.get(factory)
    if cached is None:
        cached = type(f"Tracked{factory.__name__}", (_TrackingMixin, factory), {})
        _tracked_factory_cache[factory] = cached
    return cached



def connect_tracked(
    path: Path | str, *, tracking_path: Path | str | None = None, connect_fn=None, **kwargs,
) -> sqlite3.Connection:
    """``sqlite3.connect`` that registers the connection for the lifetime of the fd (released on
    ``close()``). Use for any database that might be byte-probed (``state.db``, ``kanban.db``).
    Open and registration happen together under ``registry._live_lock`` so a concurrent
    :func:`read_header_bytes_preopen` cannot slip between them and cancel this connection's locks."""
    opener = connect_fn if connect_fn is not None else sqlite3.connect
    kwargs["factory"] = _tracking_factory(kwargs.get("factory", sqlite3.Connection))

    with registry._live_lock:
        conn = opener(str(path), **kwargs)
        try:
            resolved = registry._key(tracking_path) if tracking_path is not None else _canonical_db_path(conn)
            if resolved is None:
                return conn  # in-memory / unnamed: nothing on disk to byte-probe
            if not isinstance(conn, _TrackingMixin):
                # The opener substituted its own factory and discarded ours (test doubles
                # simulating FTS5-less runtimes do this). Retag the instance's class so close()
                # still releases the registry entry rather than silently losing probe safety.
                conn = _retrofit_tracking(conn, resolved)
            registry._track_key(resolved)
            release = _ReleaseOnClose(resolved)
            try:
                # Confirm registration without running SQL (a statement would read the schema and
                # wait on locks): sqlite3 holds a reference to the callable while it is registered.
                before = sys.getrefcount(release)
                conn.create_function(_RELEASE_FUNCTION, 0, release)
                if sys.getrefcount(release) == before:  # dropped: nothing would release the entry
                    raise sqlite3.ProgrammingError("connection factory did not register the release function")
            except Exception:
                registry._track_key(resolved, -1)  # the release object can never fire: take the count back
                raise
            release.armed = True
            conn._hermes_tracked_path = resolved
            return conn
        except Exception:
            try:
                # Close via sqlite3 directly: the tracking entry was either never made or is
                # being unwound here.
                sqlite3.Connection.close(conn)
            except Exception:
                pass
            raise



def _retrofit_tracking(conn: sqlite3.Connection, resolved: str) -> sqlite3.Connection:
    """Give an already-open connection untrack-on-close semantics by swapping ``__class__`` for
    one mixing in the tracking ``close()`` (used when an opener ignored the factory we asked for)."""
    cls = type(conn)
    try:
        conn.__class__ = _tracking_factory(cls)  # type: ignore[assignment]
        return conn
    except TypeError as exc:
        raise registry.UntrackableConnectionError(
            f"connection to {resolved} uses factory {cls.__name__}, which "
            "cannot release its tracking entry on close; byte-probe safety "
            "for this database would be silently lost"
        ) from exc



def page_count_bytes(conn: sqlite3.Connection) -> Optional[int]:
    """Logical database size in bytes (``page_count * page_size``, the header field at offset 28)
    read via PRAGMA over *conn* so no new fd is opened. ``None`` when the pragmas cannot be read."""
    try:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        return int(page_count) * int(page_size)
    except (sqlite3.Error, TypeError, IndexError, ValueError) as exc:
        logger.debug("page_count/page_size unavailable: %s", exc)
        return None



def file_length_matches_header(conn: sqlite3.Connection) -> Optional[bool]:
    """Whether the file on disk is at least as long as the header claims ("torn extend" check),
    without opening the file (PRAGMA over *conn* + ``stat()``). Advisory in WAL mode: a freshly
    committed page may still live in ``-wal`` so the main file legitimately lags."""
    path_str = _canonical_db_path(conn)
    if path_str is None:
        return None
    logical = page_count_bytes(conn)
    if not logical:
        return None
    try:
        return os.path.getsize(path_str) >= logical
    except OSError:
        return None

