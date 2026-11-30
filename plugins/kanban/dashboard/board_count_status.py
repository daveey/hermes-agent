"""Private SQLite status source for exact P2 count deltas, without Python FULL rows.

Only the keeper survives a read; it holds memory, never a board/WAL handle. The
borrowed board is still opened/closed through generation guards on every refresh.
"""
import sqlite3
import uuid
import weakref

_SCHEMA = 'board_count_status'
_READ = frozenset((sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                   sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT, sqlite3.SQLITE_RECURSIVE))
_WRITE = frozenset((sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                    sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_REINDEX))


def _authorize(action, first, second, database, _trigger):
    # open_ro may have used mode=rw to initialize absent WAL sidecars. query_only
    # cannot distinguish attached memory from main, so enforce that distinction
    # independently BEFORE allowing private writes. No DDL/PRAGMA/ATTACH escape.
    if action in _READ or (action in _WRITE and database == _SCHEMA):
        return sqlite3.SQLITE_OK
    # No argument does not imply read-only (e.g. incremental_vacuum writes).
    # Only our query_only toggle and read-only attachment inspection are needed.
    if action == sqlite3.SQLITE_PRAGMA and first in ('query_only', 'database_list'):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class StatusSource:
    def __init__(self):
        self.uri = f'file:board-count-{uuid.uuid4().hex}?mode=memory&cache=shared'
        self.keeper = sqlite3.connect(self.uri, uri=True, check_same_thread=False)
        # A finalizer is installed only after successful construction. Dropping
        # an evicted/failed state closes its keeper, including native catalog
        # callers; no board handle or transaction survives with the source.
        weakref.finalize(self, self.keeper.close)

    def attach(self, conn):
        conn.execute(f'ATTACH DATABASE ? AS {_SCHEMA}', (self.uri,))
        conn.set_authorizer(_authorize)
        conn.execute('PRAGMA query_only=OFF')

    def build(self, conn):
        conn.execute(f'CREATE TABLE {_SCHEMA}.statuses AS SELECT id, status FROM main.tasks')
        conn.execute(f'CREATE UNIQUE INDEX {_SCHEMA}.status_id ON statuses(id)')

    def before(self, conn, placeholders, ids):
        return conn.execute(f'SELECT id, status FROM {_SCHEMA}.statuses WHERE id IN ({placeholders})', ids)

    def replace(self, conn, placeholders, ids, now):
        conn.execute(f'DELETE FROM {_SCHEMA}.statuses WHERE id IN ({placeholders})', ids)
        for tid, status in now.items():
            conn.execute(f'INSERT INTO {_SCHEMA}.statuses VALUES (?, ?)', (tid, status))
