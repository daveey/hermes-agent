"""Source-only, restricted thirteen-table SQL callback evaluator over CP123.

NOT a LocalCoordination replacement, backend selector, importer or provisioner.
Importing this module activates nothing. The explicitly supplied remote owns its
scope and implements call(method, path, **body); no config/env or local file is
consulted. Callbacks must be side-effect-free outside this evaluator: a proven
409 revision conflict may discard their result and recompute on a fresh cut.
Unknown replace outcomes are never replayed. Connections/results must not escape
as lazy cursors or other connection-dependent objects.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from hermes_cli.control_plane import ControlPlaneError

from persistence.core.errors import AuthorityRefusal
from tests.persistence.aurora.legacy._bindings import ensure_binding_tables
from tests.persistence.aurora.legacy._coordination import _ensure_handoffs_table
from tests.persistence.aurora.legacy._local import _translate_sqlite_error
from tests.persistence.aurora.legacy._routing import ensure_routing_peers_table
from tests.persistence.aurora.legacy._worker_executions import ensure_worker_tables
from persistence.aurora._worker_graph_rows import DOMAINS, TABLES, bad, clocks, snapshots
from tests.persistence.aurora.legacy._worker_graph_sql import Connection

T = TypeVar('T')
_MAX_ATTEMPTS = 4


class Remote(Protocol):
    def call(self, method: str, path: str, **body: Any) -> Any: ...


def _setup(conn: sqlite3.Connection) -> None:
    conn.execute('PRAGMA temp_store=MEMORY')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('CREATE TABLE coordination ('
                 'namespace TEXT, key TEXT, value TEXT NOT NULL, PRIMARY KEY(namespace,key))')
    ensure_binding_tables(conn)
    ensure_routing_peers_table(conn)
    ensure_worker_tables(conn)
    _ensure_handoffs_table(conn)


def _hydrate(conn: sqlite3.Connection, snapshot: dict[str, Any]) -> None:
    for table in TABLES:
        columns = tuple(table.columns)
        values = []
        for row in snapshot[table.domain][table.label]:
            if table.domain == 'metadata':
                values.append(('state_meta', row['key'], json.dumps(row['value'])))
            else:
                values.append(tuple(float(row[c]) if table.columns[c][0] == 'f' and row[c] is not None
                                    else row[c] for c in columns))
        if table.domain == 'metadata':
            columns = ('namespace', *columns)
        conn.executemany(f'INSERT INTO {table.sql}({",".join(columns)}) '
                         f'VALUES({",".join("?" for _ in columns)})', values)


def _extract(conn: sqlite3.Connection) -> dict[str, Any]:
    result: dict[str, Any] = {domain: {} for domain in DOMAINS}
    for table in TABLES:
        found = [dict(row) for row in conn.execute(
            f'SELECT {",".join(table.columns)} FROM {table.sql} ORDER BY rowid')]
        if table.domain == 'metadata':
            if conn.execute("SELECT 1 FROM coordination WHERE namespace IS NULL OR namespace != 'state_meta'").fetchone():
                raise bad()
            for row in found:
                try:
                    row['value'] = json.loads(row['value'])
                except (TypeError, ValueError) as exc:
                    raise bad() from exc
                if not isinstance(row['value'], str):
                    raise bad()
        result[table.domain][table.label] = found
    return snapshots(result)


_TABLE_NAMES = frozenset(t.sql for t in TABLES)
_SQL_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT,
                          sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_FUNCTION,
                          sqlite3.SQLITE_RECURSIVE, sqlite3.SQLITE_CREATE_TABLE})


def _authorize(action: int, arg1: str | None, arg2: str | None,
               database: str | None, source: str | None) -> int:
    # Callbacks may use existing tables, not attach databases, create unported
    # domains, disable fences, write files, or load extensions. sqlite_master is
    # read-only for the existing table_exists helper. This is not a hostile-code
    # Python sandbox: callers are trusted side-effect-free graph closures.
    del source
    if action not in _SQL_ACTIONS or database not in (None, 'main'):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_CREATE_TABLE and arg1 not in _TABLE_NAMES:
        return sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
        # SQLite asks INSERT sqlite_master even for CREATE TABLE IF NOT EXISTS
        # on an existing table. CREATE is allowed only for already-present graph
        # names; DROP/ALTER and writable_schema are denied, so this is a no-op.
        schema_access = arg1 == 'sqlite_master' and action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT)
        if arg1 not in _TABLE_NAMES and not schema_access:
            return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and arg2 in ('load_extension', 'writefile', 'readfile'):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _evaluate(snapshot: dict[str, Any], fn: Callable[[sqlite3.Connection], T], *, write: bool) -> tuple[T, dict[str, Any]]:
    conn = sqlite3.connect(':memory:', factory=Connection)
    try:
        conn.row_factory = sqlite3.Row
        _setup(conn)
        conn.execute('BEGIN')
        _hydrate(conn, snapshot)
        if not write:
            conn.execute('PRAGMA query_only=ON')
        conn.policy = _authorize
        conn.restricted = True
        result = fn(conn)
        conn.restricted = False
        conn.set_authorizer(None)
        return result, _extract(conn) if write else snapshot
    finally:
        # Includes cancellation/SystemExit/KeyboardInterrupt, not only Exception.
        conn.close()


def transition(remote: Remote, fn: Callable[[sqlite3.Connection], T], *, write: bool) -> T:
    """Evaluate one coherent cut; publish all four domains before returning.

    Only a revision_conflict caused by an actual ControlPlaneError HTTP409 is
    recomputable, at most four whole-snapshot attempts. No single-domain reads,
    no second ledger, no setup callback and no persistent SQL mirror exist here.
    Unported SQL fails rather than fabricating empty domain tables. This narrow
    primitive supports only the graph, not arbitrary LocalCoordination clients.
    """
    for attempt in range(_MAX_ATTEMPTS):
        response = remote.call('POST', 'worker-graph/read')
        if not isinstance(response, dict) or response.keys() != {'revisions', *DOMAINS}:
            raise bad()
        revisions = clocks(response['revisions'])
        snapshot = snapshots({domain: response[domain] for domain in DOMAINS})
        if write and any(value == 2**63-1 for value in revisions.values()):
            raise bad()
        try:
            result, proposed = _evaluate(snapshot, fn, write=write)
        except sqlite3.Error as exc:
            raise _translate_sqlite_error(exc) from exc
        if not write:
            return result
        try:
            ack = remote.call('POST', 'worker-graph/replace', expected_revisions=revisions, **proposed)
        except AuthorityRefusal as exc:
            cause = exc.__cause__
            if (exc.reason != 'revision_conflict' or not isinstance(cause, ControlPlaneError)
                    or cause.status != 409 or attempt == _MAX_ATTEMPTS-1):
                raise
            continue
        if not isinstance(ack, dict) or ack.keys() != {'revisions'}:
            raise bad()
        if clocks(ack['revisions']) != {domain: old+1 for domain, old in revisions.items()}:
            raise bad()
        return result
    raise AssertionError('unreachable bounded worker graph transition')
