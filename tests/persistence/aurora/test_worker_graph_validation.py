"""Wire scalars, all thirteen caps and original schema fences."""
import sqlite3

import pytest

from tests.persistence.aurora.legacy import _worker_graph as graph
from persistence.aurora._worker_graph_rows import DOMAINS, TABLES, valid_value
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import worker_graph_helpers as helpers

owned_graph = helpers.owned_graph


@pytest.mark.parametrize('table', TABLES, ids=lambda t: t.domain+'-'+t.label)
def test_every_table_cap_and_exact_row_shape(owned_graph, table):
    state = owned_graph
    state.snapshot[table.domain][table.label] = [{}] * (table.cap+1)
    with pytest.raises(PersistenceError):
        graph.transition(state.remote, lambda c: pytest.fail('oversized callback'), write=False)
    state.snapshot[table.domain][table.label] = [{}]
    with pytest.raises(PersistenceError):
        graph.transition(state.remote, lambda c: pytest.fail('missing columns'), write=False)
    assert state.replaces == 0


@pytest.mark.parametrize('value,kind,valid', [
    (None, 's?', True), (None, 's', False), ('', 's', True), ('🌊', 's', True),
    ('\x00', 's', False), ('\ud800', 's', False), (1, 's', False),
    (-(2**63), 'i', True), (2**63-1, 'i', True), (-(2**63)-1, 'i', False),
    (2**63, 'i', False), (True, 'i', False), (1.0, 'i', False),
    (0, 'f', True), (-1.0, 'f', True), (1e300, 'f', True),
    (True, 'f', False), ('1', 'f', False), (float('nan'), 'f', False),
    (float('inf'), 'f', False), (10**1000, 'f', False),
])
def test_wire_scalar_contract(value, kind, valid):
    assert valid_value(value, kind) is valid


@pytest.mark.parametrize('domain', DOMAINS)
def test_ack_requires_every_clock_advance(owned_graph, domain):
    state = owned_graph
    state.replace_reply = 200, {'revisions': {d: 1 if d != domain else 0 for d in DOMAINS}}
    with pytest.raises(PersistenceError):
        graph.transition(state.remote, lambda c: 1, write=True)
    assert state.reads == state.replaces == 1


def test_setup_memory_fk_and_exact_graph(owned_graph, monkeypatch):
    original = graph._setup

    def setup(conn):
        original(conn)
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert conn.execute('PRAGMA temp_store').fetchone()[0] == 2
        assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
            t.sql for t in TABLES}
    monkeypatch.setattr(graph, '_setup', setup)
    graph.transition(owned_graph.remote, lambda c: 1, write=False)


@pytest.mark.parametrize('table,rows', [
    ('gateway_routing', [dict(scope='same', session_key='key', entry_json='raw', updated_at=1)]*2),
    ('worker_receipts', [dict(execution_id='root', sequence=1, payload_digest='raw', result_json='{}')]*2),
])
def test_duplicate_composite_keys_refuse_before_callback(owned_graph, table, rows):
    state = owned_graph
    state.snapshot['workers']['executions'] = [helpers.execution()]
    spec = next(t for t in TABLES if t.sql == table)
    state.snapshot[spec.domain][spec.label] = rows
    with pytest.raises(PersistenceError):
        graph.transition(state.remote, lambda c: pytest.fail('duplicate callback'), write=False)
    assert state.replaces == 0


def test_orphan_mutation_foreign_key_is_enabled(owned_graph):
    state = owned_graph
    state.snapshot['workers']['executions'] = [helpers.execution()]
    state.snapshot['workers']['receipts'] = [dict(execution_id='root', sequence=1, payload_digest='raw', result_json='{}')]
    with pytest.raises(PersistenceError):
        graph.transition(state.remote, lambda c: c.execute('DELETE FROM worker_executions'), write=True)
    assert state.replaces == 0


def test_authorizer_denies_unported_schema_and_file_functions():
    for action, arg1, arg2, database in [
        (sqlite3.SQLITE_READ, 'sessions', 'id', 'main'),
        (sqlite3.SQLITE_READ, 'state_meta', 'value', 'outside'),
        (sqlite3.SQLITE_CREATE_TABLE, 'sessions', None, 'main'),
        (sqlite3.SQLITE_UPDATE, 'sqlite_master', 'sql', 'main'),
        (sqlite3.SQLITE_FUNCTION, None, 'writefile', None),
        (sqlite3.SQLITE_FUNCTION, None, 'readfile', None),
        (sqlite3.SQLITE_FUNCTION, None, 'load_extension', None),
    ]:
        assert graph._authorize(action, arg1, arg2, database, None) == sqlite3.SQLITE_DENY


@pytest.mark.parametrize('value', [-1, 2**63, 1.0, True, '0', None])
def test_invalid_revision_refuses_before_callback(owned_graph, value):
    owned_graph.snapshot['revisions']['workers'] = value
    with pytest.raises(PersistenceError):
        graph.transition(owned_graph.remote, lambda c: pytest.fail('invalid clock callback'), write=False)
    assert owned_graph.replaces == 0


def test_orphan_and_duplicate_preflight_before_evaluator(owned_graph, monkeypatch):
    from persistence.aurora._worker_graph_rows import snapshots
    state = owned_graph
    state.snapshot['workers']['executions'] = [helpers.execution()]
    row = dict(execution_id='absent', sequence=1, payload_digest='raw', result_json='{}')
    state.snapshot['workers']['receipts'] = [row]
    cut = {d: state.snapshot[d] for d in DOMAINS}
    with pytest.raises(PersistenceError):
        snapshots(cut)
    state.snapshot['workers']['receipts'] = [row | {'execution_id': 'root'}]*2
    with pytest.raises(PersistenceError):
        snapshots(cut)



@pytest.mark.parametrize('sql,parameters', [
    ("SELECT value FROM coordination WHERE namespace='outside'", ()),
    ("SELECT value FROM coordination WHERE namespace='STATE_META' AND key=?", ('k',)),
    ("DELETE FROM coordination WHERE namespace='outside'", ()),
    ("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", ('sessions',)),
    ("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", ('telegram_dm_topic_bindings',)),
    ('INSERT INTO coordination VALUES(?,?,?)', ('outside', 'k', '"v"')),
])
def test_unported_namespaces_and_schema_probes_refuse(owned_graph, sql, parameters):
    with pytest.raises(PersistenceError):
        graph.transition(owned_graph.remote, lambda c: c.execute(sql, parameters).fetchall(), write=True)
    assert owned_graph.replaces == 0


def test_reused_cursor_bound_namespace_and_schema_reauthorized(owned_graph):
    def callback(conn):
        cursor = conn.cursor()
        assert cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", ('state_meta',)).fetchone()
        with pytest.raises(sqlite3.DatabaseError):
            cursor.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", ('sessions',))
        with pytest.raises(sqlite3.DatabaseError):
            cursor.executemany('INSERT INTO coordination VALUES(?,?,?)', [('state_meta', 'k', '"v"'), ('outside', 'k', '"v"')])
        with pytest.raises(sqlite3.DatabaseError):
            conn.executescript('SELECT 1;')
        with pytest.raises(sqlite3.DatabaseError):
            conn.cursor(factory=sqlite3.Cursor)
        return 1
    assert graph.transition(owned_graph.remote, callback, write=True) == 1


def test_snapshot_envelope_and_script_guards():
    from persistence.aurora._worker_graph_rows import snapshots
    from tests.persistence.aurora.legacy._worker_graph_sql import Connection
    cut = {d: helpers.empty()[d] for d in DOMAINS}
    with pytest.raises(PersistenceError):
        snapshots(cut | {'outside': {}})
    conn = sqlite3.connect(':memory:', factory=Connection)
    try:
        conn.restricted = True
        conn.policy = graph._authorize
        with pytest.raises(sqlite3.DatabaseError):
            conn.executescript('SELECT 1;')
    finally:
        conn.close()


def test_supported_metadata_sql_shapes(owned_graph):
    def callback(conn):
        conn.execute('INSERT INTO coordination VALUES(?,?,?)', ('state_meta', 'k', '"v"'))
        assert conn.execute("SELECT value FROM coordination WHERE namespace='state_meta' AND key=?", ('k',)).fetchone()[0] == '"v"'
        assert conn.execute("UPDATE coordination SET value=? WHERE namespace='state_meta' AND key=?", ('"updated"', 'k')).rowcount == 1
        assert conn.execute("SELECT key,value FROM coordination WHERE namespace='state_meta' AND key LIKE ? ESCAPE '\\' ORDER BY rowid", ('%',)).fetchone()[0] == 'k'
        assert conn.execute("DELETE FROM coordination WHERE namespace='state_meta' AND key=?", ('k',)).rowcount == 1
        assert conn.execute('SELECT count(*) FROM coordination').fetchone()[0] == 0
        return 1
    assert graph.transition(owned_graph.remote, callback, write=True) == 1