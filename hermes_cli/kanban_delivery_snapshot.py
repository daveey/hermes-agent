"""Apply-local decoded request custody, validated under the board writer.

Only immutable parsed input is prepared outside the reservation. Every use checks
ledger revision and schema identity; no cached hold/release decision is stored.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import sqlite3
from dataclasses import dataclass

_TABLE = 'kanban_delivery_revision'
_DDL = f'CREATE TABLE {_TABLE} (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)'
_TRIGGERS = {
    f'kanban_delivery_revision_{op.lower()}':
    f'CREATE TRIGGER kanban_delivery_revision_{op.lower()} AFTER {op} ON containment_delivery '
    f'BEGIN UPDATE {_TABLE} SET revision=revision+1 WHERE id=1; END'
    for op in ('INSERT', 'UPDATE', 'DELETE')
}


@dataclass(frozen=True)
class Snapshot:
    conn: sqlite3.Connection
    identity: tuple
    token: tuple
    operations: tuple


_SNAPSHOT: contextvars.ContextVar[Snapshot | None] = contextvars.ContextVar('delivery_snapshot', default=None)


def _namespace(conn):
    if any(row[1] not in {'main', 'temp'} for row in conn.execute('PRAGMA database_list')):
        return False
    return not conn.execute('SELECT 1 FROM sqlite_temp_master WHERE name IN (?,?,?) LIMIT 1',
                            ('containment_delivery', _TABLE, 'kanban_sync_state')).fetchone()


def _identity(conn):
    from hermes_cli.kanban_db_sync import sync_state
    state = sync_state(conn)
    return (state['board_id'], state['gateway_id']) if state else None


def _token(conn):
    row = conn.execute(f'SELECT revision FROM {_TABLE} WHERE id=1').fetchone()
    if row is None or type(row[0]) is not int or not 0 <= row[0] < 9223372036854775807:
        return None
    return (conn.execute('PRAGMA schema_version').fetchone()[0], row[0])


def _stored(conn):
    return dict(conn.execute("SELECT name,sql FROM sqlite_master WHERE name=? OR name IN (?,?,?)",
                             (_TABLE, *_TRIGGERS)))


def _trusted(conn):
    stored = _stored(conn)
    return stored.get(_TABLE) == _DDL and all(stored.get(k) == v for k, v in _TRIGGERS.items())


def _install(conn):
    """Fixed-size migration outside the bounded reservation; readers never repair."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='containment_delivery'").fetchone():
        return False
    if _trusted(conn):
        return True
    from hermes_cli.kanban_db_connect import write_txn
    with write_txn(conn):
        # Another connection can win the cold installation or repair while this
        # caller waits for the writer. Only the locked schema is authoritative.
        stored = _stored(conn)
        if _TABLE in stored and stored[_TABLE] != _DDL:
            return False
        if _TABLE not in stored:
            conn.execute(_DDL)
            conn.execute(f'INSERT INTO {_TABLE} VALUES (1,0)')
        for name, ddl in _TRIGGERS.items():
            if stored.get(name) != ddl:
                conn.execute(f'DROP TRIGGER IF EXISTS {name}')
                conn.execute(ddl)
    return True


def _prepare(conn):
    if conn.in_transaction or not _namespace(conn) or not _install(conn):
        return None
    # Bind schema trust, counter and decoded rows to ONE read snapshot. A trigger
    # dropped between migration and this read must never acquire a trusted token.
    conn.execute('BEGIN')
    try:
        if not _namespace(conn) or not _trusted(conn):
            return None
        identity, before = _identity(conn), _token(conn)
        if identity is None or before is None:
            return None
        operations = []
        for (raw,) in conn.execute('SELECT op_json FROM containment_delivery WHERE board=? AND gateway=? AND confirmed>=0', identity):
            try:
                op = json.loads(raw)
            except (ValueError, TypeError):
                op = None  # retained in order: corruption is a hold, not request absence
            if not isinstance(op, dict):
                operations.append(None)
            elif op.get('op') == 'contain':
                operations.append(op)
        return Snapshot(conn, identity, before, tuple(operations))
    finally:
        conn.rollback()  # read-only; no commit hooks or observer publication


@contextlib.contextmanager
def page_snapshot(conn, *, enabled):
    snapshot = None
    if enabled:
        try:
            snapshot = _prepare(conn)
        except (RecursionError, OverflowError):
            # An unreachable later malformed request must not become an eager
            # error. The original ordered reader retains its own error behavior.
            snapshot = None
    token = _SNAPSHOT.set(snapshot)
    try:
        yield
    finally:
        _SNAPSHOT.reset(token)


def operations(conn):
    """None means original reader, including after any untrusted schema change."""
    cached = _SNAPSHOT.get()
    if cached is None or cached.conn is not conn or not conn.in_transaction or not _namespace(conn):
        return None
    # Check schema before touching the counter: DROP/recreate or a removed trigger
    # invalidates the token even when the replacement counter has the old value.
    if conn.execute('PRAGMA schema_version').fetchone()[0] != cached.token[0]:
        return None
    if cached.identity != _identity(conn) or cached.token != _token(conn):
        return None
    return cached.operations
