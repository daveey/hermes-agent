"""Empty batches must not bypass the source-only graph SQL admission fence."""
import copy
import sqlite3

import pytest

from tests.persistence.aurora.legacy import _worker_graph as graph
from tests.persistence.aurora.legacy._worker_executions import AuroraWorkerExecutions
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import worker_graph_helpers as helpers

owned_graph = helpers.owned_graph


def batch(kind):
    if kind == 'list':
        return []
    if kind == 'tuple':
        return ()
    rows = (row for row in [('sid',)])
    next(rows)
    return rows  # genuinely exhausted, not merely a fresh empty generator


@pytest.mark.parametrize('entry', ['connection', 'cursor'])
@pytest.mark.parametrize('kind', ['list', 'tuple', 'exhausted'])
@pytest.mark.parametrize('sql', [
    'DELETE FROM sessions',
    'DELETE FROM sessions WHERE id=?',
    "DELETE FROM coordination WHERE namespace='outside'",
    "INSERT INTO coordination VALUES('outside',?,?)",
    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
    'DELETE FROM temp.sessions',
    'ATTACH DATABASE ? AS unported',
    # Even supported SQL cannot be authorized with absent parameter bindings.
    'INSERT INTO coordination VALUES(?,?,?)',
])
def test_empty_batch_refuses_before_publication(owned_graph, entry, kind, sql):
    state = owned_graph
    before = copy.deepcopy(state.snapshot)

    def callback(conn):
        target = conn if entry == 'connection' else conn.cursor()
        return target.executemany(sql, batch(kind)).rowcount

    with pytest.raises(PersistenceError):
        graph.transition(state.remote, callback, write=True)
    assert state.snapshot == before
    assert state.reads == 1 and state.replaces == 0
    assert [path for path, _ in state.requests] == ['/v1/coordination/worker-graph/read']


@pytest.mark.parametrize('kind', ['list', 'tuple', 'exhausted'])
@pytest.mark.parametrize('sql', [
    "DELETE FROM coordination WHERE namespace='outside'",
    'DELETE FROM sessions',
    'INSERT INTO coordination VALUES(?,?,?)',
])
def test_cached_cursor_empty_batch_refuses_without_dummy_mutation(owned_graph, kind, sql):
    def callback(conn):
        cursor = conn.cursor()
        cursor.execute('INSERT INTO coordination VALUES(?,?,?)', ('state_meta', 'kept', '"v"'))
        cursor.execute('SELECT key,value FROM coordination')
        # A previous successful statement/cursor must confer no admission.
        changes = conn.total_changes
        with pytest.raises(sqlite3.DatabaseError, match='empty.*batch'):
            cursor.executemany(sql, batch(kind))
        assert conn.total_changes == changes
        assert [tuple(row) for row in conn.execute('SELECT key,value FROM coordination')] == [('kept', '"v"')]
        return 'caught'

    assert graph.transition(owned_graph.remote, callback, write=True) == 'caught'
    assert owned_graph.snapshot['metadata']['entries'] == [{'key': 'kept', 'value': 'v'}]


@pytest.mark.parametrize('entry', ['connection', 'cursor'])
@pytest.mark.parametrize('kind', ['list', 'tuple', 'exhausted'])
def test_real_receipt_empty_batch_cannot_publish_success(owned_graph, entry, kind):
    state = owned_graph
    state.snapshot['workers']['executions'] = [helpers.execution()]
    before = copy.deepcopy(state.snapshot)
    repo = AuroraWorkerExecutions(state.local)
    reached = []

    def handler(conn, sid, payload):
        reached.append(sid)
        target = conn if entry == 'connection' else conn.cursor()
        target.executemany('DELETE FROM sessions WHERE id=?', batch(kind))
        return {'completed': True}

    with pytest.raises(PersistenceError):
        repo._apply_receipt(epoch=1, execution_id='root', session_id='sid', generation=2,
                            sequence=1, operation='empty', payload={}, handlers={'empty': handler})
    assert reached == ['sid']
    assert state.snapshot == before
    assert state.snapshot['workers']['receipts'] == []
    row = state.snapshot['workers']['executions'][0]
    assert row['last_sequence'] == 0 and row['status'] == 'registered'
    assert set(state.snapshot['revisions'].values()) == {0}
    assert state.reads == 1 and state.replaces == 0


@pytest.mark.parametrize('entry', ['connection', 'cursor'])
def test_nonempty_single_pass_batches_keep_first_row_and_reauthorize(owned_graph, entry):
    sql = 'INSERT INTO coordination VALUES(?,?,?)'

    def callback(conn):
        target = conn if entry == 'connection' else conn.cursor()
        rows = iter([('state_meta', 'first', '"one"'), ('state_meta', 'second', '"two"')])
        assert target.executemany(sql, rows).connection is conn
        with pytest.raises(sqlite3.DatabaseError):
            target.executemany(sql, iter([('state_meta', 'third', '"three"'), ('outside', 'bad', '"bad"')]))
        return [tuple(row) for row in conn.execute('SELECT key,value FROM coordination')]

    assert graph.transition(owned_graph.remote, callback, write=True) == [
        ('first', '"one"'), ('second', '"two"'), ('third', '"three"')]
    assert owned_graph.snapshot['metadata']['entries'] == [
        {'key': 'first', 'value': 'one'}, {'key': 'second', 'value': 'two'}, {'key': 'third', 'value': 'three'}]