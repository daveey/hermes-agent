"""Complete-statement namespace admission, including unexecuted SQL branches."""
import copy
import sqlite3

import pytest

from tests.persistence.aurora.legacy import _worker_graph as graph
from persistence.core.errors import PersistenceError
from tests.persistence.aurora import worker_graph_helpers as helpers

owned_graph = helpers.owned_graph


@pytest.mark.parametrize('sql,parameters', [
    # Exact independent WG-1 reproductions: neither may publish fabricated emptiness.
    ("INSERT INTO coordination VALUES('state_meta','k',coalesce((SELECT value FROM coordination WHERE namespace='outside'),'\"v\"'))", ()),
    ("INSERT INTO coordination VALUES('state_meta','k','\"v\"') RETURNING (SELECT count(*) FROM coordination WHERE namespace='outside')", ()),
    # Parameterized values, explicit columns, replacement and nested key expressions.
    ("INSERT INTO coordination VALUES(?,?,coalesce((SELECT value FROM coordination WHERE namespace=?),?))", ('state_meta', 'k', 'outside', '"v"')),
    ("INSERT OR REPLACE INTO coordination(namespace,key,value) VALUES('state_meta','k',(SELECT coalesce(max(value),'\"v\"') FROM coordination WHERE namespace='outside'))", ()),
    ("INSERT INTO coordination VALUES('state_meta',coalesce((SELECT key FROM coordination WHERE namespace='outside'),'k'),'\"v\"')", ()),
    # Unreviewed suffixes/subqueries are refused even if they read populated domains.
    ("INSERT INTO coordination VALUES('state_meta','k','\"v\"') RETURNING key", ()),
    ("INSERT INTO coordination VALUES('state_meta','k',(SELECT '\"v\"'))", ()),
    # A dormant CASE arm or WHERE 0 is not permission to inspect an unhydrated domain.
    ("INSERT INTO coordination VALUES('state_meta','k',CASE WHEN 0 THEN (SELECT value FROM coordination WHERE namespace='outside') ELSE '\"v\"' END)", ()),
    ("INSERT INTO coordination VALUES('state_meta','k',coalesce((SELECT value FROM coordination WHERE namespace='outside' AND 0),'\"v\"'))", ()),
    ("INSERT INTO coordination VALUES('state_meta','k','\"v\"') ON CONFLICT(namespace,key) DO UPDATE SET value=(SELECT value FROM coordination WHERE namespace='outside') WHERE 0", ()),
    ("INSERT INTO coordination VALUES('state_meta','k','\"v\"') ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value WHERE NOT EXISTS(SELECT 1 FROM coordination WHERE namespace='outside')", ()),
    ("INSERT INTO coordination VALUES('state_meta','k','\"v\"') ON CONFLICT(namespace,key) DO NOTHING RETURNING (SELECT count(*) FROM coordination WHERE namespace='outside')", ()),
    # Multiple rows and insert-select/no-op branches are outside the admitted grammar.
    ("INSERT INTO coordination VALUES('state_meta','k','\"v\"'),('outside','probe','\"v\"') ON CONFLICT(namespace,key) DO NOTHING", ()),
    ("INSERT INTO coordination SELECT 'outside','k','\"v\"' WHERE 0", ()),
    ("INSERT INTO coordination VALUES('state_meta','k','\"v\"') ON CONFLICT(namespace,key) DO UPDATE SET namespace='outside' WHERE 0", ()),
])
@pytest.mark.parametrize('populated', [False, True], ids=['empty', 'conflicting-key'])
def test_unreviewed_insert_statements_refuse_before_replace(owned_graph, sql, parameters, populated):
    state = owned_graph
    if populated:
        state.snapshot['metadata']['entries'] = [{'key': 'k', 'value': 'original'}]
    before = copy.deepcopy(state.snapshot)
    with pytest.raises(PersistenceError):
        graph.transition(state.remote, lambda c: c.execute(sql, parameters).fetchall(), write=True)
    assert state.reads == 1 and state.replaces == 0
    assert state.snapshot == before
    assert [path for path, _ in state.requests] == ['/v1/coordination/worker-graph/read']


@pytest.mark.parametrize('sql,parameters,key,value', [
    ("INSERT INTO coordination VALUES('state_meta','k','\"v\"')", (), 'k', 'v'),
    ("INSERT INTO coordination VALUES('state_meta',?,?)", ('k', '"v"'), 'k', 'v'),
    ("INSERT INTO coordination VALUES(?,?,?)", ('state_meta', 'k', '"v"'), 'k', 'v'),
    ("INSERT OR REPLACE INTO coordination VALUES('state_meta','k','\"v\"')", (), 'k', 'v'),
    ("INSERT INTO coordination VALUES('state_meta',?,?) ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", ('k', '"v"'), 'k', 'v'),
    ("INSERT INTO coordination (namespace, key, value) VALUES ('state_meta', ?, ?) ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value", ('k', '"v"'), 'k', 'v'),
    # SQL-looking text is still only a literal; escaped quotes must not end its token.
    ("INSERT INTO coordination VALUES('state_meta','it''s, SELECT outside','\"RETURNING (SELECT value FROM coordination)\"')", (), "it's, SELECT outside", 'RETURNING (SELECT value FROM coordination)'),
])
def test_supported_insert_and_upsert_publish_exact_metadata(owned_graph, sql, parameters, key, value):
    state = owned_graph
    if 'REPLACE' in sql or 'CONFLICT' in sql:
        state.snapshot['metadata']['entries'] = [{'key': key, 'value': 'old'}]
    assert graph.transition(state.remote, lambda c: c.execute(sql, parameters).rowcount, write=True) == 1
    assert state.snapshot['metadata']['entries'] == [{'key': key, 'value': value}]
    assert state.reads == state.replaces == 1


@pytest.mark.parametrize('many', [False, True], ids=['cached-execute', 'executemany'])
def test_bound_upsert_namespace_is_checked_for_every_parameter_set(owned_graph, many):
    sql = ('INSERT INTO coordination VALUES(?,?,?) '
           'ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value')
    rows = [('state_meta', 'k', '"v"'), ('outside', 'k', '"v"')]

    def callback(conn):
        cursor = conn.cursor()
        if many:
            cursor.executemany(sql, rows)
        else:
            for row in rows:
                cursor.execute(sql, row)

    with pytest.raises(PersistenceError):
        graph.transition(owned_graph.remote, callback, write=True)
    assert owned_graph.replaces == 0
    assert owned_graph.snapshot['metadata']['entries'] == []


@pytest.mark.parametrize('many', [False, True], ids=['cached-execute', 'executemany'])
def test_bound_upsert_namespace_refuses_at_execute_not_output_validation(owned_graph, many):
    sql = ('INSERT INTO coordination VALUES(?,?,?) '
           'ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value')
    rows = [('state_meta', 'k', '"v"'), ('outside', 'k', '"v"')]

    def callback(conn):
        cursor = conn.cursor()
        if many:
            with pytest.raises(sqlite3.DatabaseError):
                cursor.executemany(sql, rows)
        else:
            cursor.execute(sql, rows[0])
            with pytest.raises(sqlite3.DatabaseError):
                cursor.execute(sql, rows[1])
        # Catching the denied statement must leave only the admitted row, so
        # this also distinguishes immediate admission from later output checks.
        assert [tuple(row) for row in conn.execute('SELECT key,value FROM coordination')] == [('k', '"v"')]
        return 'admitted-only'

    assert graph.transition(owned_graph.remote, callback, write=True) == 'admitted-only'
    assert owned_graph.snapshot['metadata']['entries'] == [{'key': 'k', 'value': 'v'}]
    assert owned_graph.reads == owned_graph.replaces == 1
