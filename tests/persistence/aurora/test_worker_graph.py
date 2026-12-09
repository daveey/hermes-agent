"""Offline thirteen-table evaluator contract; no production adapter is installed."""
import importlib
import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from hermes_cli.control_plane import ControlPlaneError
from persistence.core.errors import AuthorityRefusal, PermanentStoreError, PersistenceError
from tests.persistence.aurora.legacy import _worker_graph as graph
from persistence.aurora._worker_graph_rows import DOMAINS, TABLES
from tests.persistence.aurora import worker_graph_helpers as helpers

owned_graph = helpers.owned_graph


def test_coherent_empty_read():
    graph = importlib.import_module('tests.persistence.aurora.legacy._worker_graph')
    class Remote:
        def call(self, method, path, **payload):
            assert method == 'POST' and path == 'worker-graph/read' and not payload
            return {
                'revisions': dict.fromkeys(('metadata', 'authority', 'ledger', 'workers'), 0),
                'metadata': {'entries': []},
                'authority': {key: [] for key in ('receipts', 'targets', 'routing', 'peers', 'epochs')},
                'ledger': {'delegations': [], 'subagents': []},
                'workers': {key: [] for key in ('executions', 'receipts', 'turn_leases', 'compression_locks', 'handoffs')},
            }
    assert graph.transition(Remote(), lambda conn: conn.execute(
        'SELECT count(*) FROM worker_executions').fetchone()[0], write=False) == 0


def test_order_null_raw_bigint_and_composite_roundtrip(owned_graph):
    state = owned_graph
    for table in TABLES:
        if table.domain == 'metadata':
            found = [{'key': 'z', 'value': '"one layer"'}, {'key': 'a', 'value': 'raw 🌊'}]
        else:
            row = {name: None if kind.endswith('?') else
                   'raw 🌊 { not json' if kind in ('s', 'u') else 0.25 if kind == 'f' else -(2**63)
                   for name, kind in table.columns.items()}
            found = [row]
            if table.sql == 'runtime_epoch':
                found = [dict(singleton=1, epoch=1, instance_id='raw 🌊')]
            if table.sql == 'worker_executions':
                found = [helpers.execution('z', owner_epoch=-(2**63), generation=2**63-1),
                         helpers.execution('a')]
            if table.sql == 'worker_receipts':
                found = [dict(execution_id=eid, sequence=seq, payload_digest='raw', result_json='not json 🌊')
                         for eid, seq in [('z', 2), ('z', 1), ('a', 1)]]
            if table.sql == 'gateway_routing':
                found = [dict(scope='same', session_key=key, entry_json='raw', updated_at=1.0) for key in ('z', 'a')]
        state.snapshot[table.domain][table.label] = found
    before = copy.deepcopy(state.snapshot)

    # The snapshot preserves one legacy string layer and every stored ordinal.
    assert graph.transition(state.remote, lambda c: json.loads(c.execute(
        'SELECT value FROM coordination ORDER BY rowid').fetchone()[0]), write=True) == '"one layer"'
    assert {k: v for k, v in state.snapshot.items() if k != 'revisions'} == {
        k: v for k, v in before.items() if k != 'revisions'}
    assert state.snapshot['revisions'] == dict.fromkeys(DOMAINS, 1)


@pytest.mark.parametrize('domain', DOMAINS)
def test_each_clock_conflict_recomputes_fresh_whole_cut(owned_graph, domain):
    state = owned_graph
    calls = []

    def competing(s, body):
        del body
        if s.replaces == 1:
            s.snapshot['revisions'][domain] += 1
            s.snapshot['metadata']['entries'] = [{'key': 'new', 'value': 'fresh'}]
    state.before_replace = competing

    def callback(conn):
        value = conn.execute('SELECT key FROM coordination').fetchone()
        calls.append(None if value is None else value[0])
        return len(calls)
    assert graph.transition(state.remote, callback, write=True) == 2
    assert calls == [None, 'new']
    assert state.reads == state.replaces == 2
    assert state.snapshot['revisions'] == {d: 2 if d == domain else 1 for d in DOMAINS}


def test_contention_bound(owned_graph):
    state = owned_graph
    state.before_replace = lambda s, b: s.snapshot['revisions'].__setitem__('workers', s.replaces)
    calls = []
    with pytest.raises(AuthorityRefusal) as error:
        graph.transition(state.remote, lambda c: calls.append(1), write=True)
    assert error.value.reason == 'revision_conflict'
    assert state.reads == state.replaces == len(calls) == 4


@pytest.mark.parametrize('status,payload', [
    (200, {}), (200, None), (200, {'revisions': {}}),
    (200, {'revisions': dict.fromkeys(DOMAINS, 0)}),
    (200, {'revisions': dict.fromkeys(DOMAINS, True)}),
    (200, b'not JSON'), (0, b''), (503, {'detail': 'unknown'}),
    (422, {'detail': {'reason': 'revision_conflict'}}),
    (409, {'detail': {'reason': 'storage_unavailable'}}),
])
def test_unknown_ack_never_replays(owned_graph, status, payload):
    state = owned_graph
    state.replace_reply = status, payload
    calls = []
    with pytest.raises(PersistenceError):
        graph.transition(state.remote, lambda c: calls.append(1), write=True)
    assert state.reads == state.replaces == len(calls) == 1


@pytest.mark.parametrize('cause', [None, SimpleNamespace(status=409), ControlPlaneError('not409', status=422)])
def test_conflict_requires_real_transport_provenance(cause):
    calls = []

    class Remote:
        def call(self, method, path, **body):
            calls.append(path)
            if path.endswith('/read'):
                return helpers.empty()
            raise AuthorityRefusal('revision_conflict') from cause
    if isinstance(cause, SimpleNamespace):
        # Python requires an exception cause; a custom exception with status is
        # still not the actual transport error and must not trigger a replay.
        cause = RuntimeError('spoofed409')
        cause.status = 409
    with pytest.raises(AuthorityRefusal):
        graph.transition(Remote(), lambda c: 1, write=True)
    assert calls == ['worker-graph/read', 'worker-graph/replace']


@pytest.mark.parametrize('domain', DOMAINS)
def test_exhaustion_refuses_before_callback(owned_graph, domain):
    state = owned_graph
    state.snapshot['revisions'][domain] = 2**63-1
    with pytest.raises(PermanentStoreError):
        graph.transition(state.remote, lambda c: pytest.fail('callback reached'), write=True)
    assert state.replaces == 0
    assert graph.transition(state.remote, lambda c: 'read okay', write=False) == 'read okay'


@pytest.mark.parametrize('mutate', [
    lambda s: s.update(extra=1),
    lambda s: s.update(revisions=[]),
    lambda s: s['revisions'].update(workers=True),
    lambda s: s['authority'].update(extra=[]),
    lambda s: s['metadata'].update(entries={}),
    lambda s: s['metadata'].update(entries=[[]]),
    lambda s: s['metadata'].update(entries=[{'key': 'x', 'value': 'y', 'extra': 1}]),
    lambda s: s['metadata'].update(entries=[{'key': '', 'value': 'x'}]),
    lambda s: s['metadata'].update(entries=[{'key': 'x', 'value': None}]),
    lambda s: s['metadata'].update(entries=[{'key': 'x', 'value': '\ud800'}]),
    lambda s: s['metadata'].update(entries=[{'key': 'x', 'value': '\x00'}]),
    lambda s: s['metadata'].update(entries=[{'key': 'x', 'value': 'a'}, {'key': 'x', 'value': 'b'}]),
    lambda s: s['metadata'].update(entries=[{'key': str(i), 'value': ''} for i in range(10001)]),
    lambda s: s['workers'].update(executions=[helpers.execution(kind='invalid')]),
    lambda s: s['workers'].update(executions=[helpers.execution(last_sequence=-1)]),
    lambda s: s['workers'].update(executions=[helpers.execution(generation=2**63)]),
    lambda s: s['workers'].update(executions=[helpers.execution(generation=True)]),
    lambda s: s['workers'].update(turn_leases=[dict(conversation_id='x', holder='h', acquired_at=float('inf'), expires_at=1.0)]),
    lambda s: s['workers'].update(receipts=[dict(execution_id='orphan', sequence=1, payload_digest='x', result_json='raw')]),
    lambda s: s['authority'].update(epochs=[dict(singleton=2, epoch=1, instance_id='x')]),
])
def test_malformed_read_refuses_before_callback(owned_graph, mutate):
    state = owned_graph
    mutate(state.snapshot)
    with pytest.raises(PersistenceError):
        graph.transition(state.remote, lambda c: pytest.fail('callback reached'), write=False)
    assert state.replaces == 0


@pytest.mark.parametrize('reply', [None, [], {'revisions': {}}, b'not JSON'])
def test_malformed_envelope(owned_graph, reply):
    owned_graph.read_reply = 200, reply
    with pytest.raises(PersistenceError):
        graph.transition(owned_graph.remote, lambda c: pytest.fail('callback reached'), write=False)
    assert owned_graph.replaces == 0


@pytest.mark.parametrize('sql', [
    "INSERT INTO coordination VALUES('other','k','\"v\"')",
    "INSERT INTO coordination VALUES('state_meta','k','{}')",
    "INSERT INTO state_meta VALUES('k',x'ff')",
    "INSERT INTO session_handoffs VALUES('h',NULL,NULL,NULL,NULL,1e999)",
])
def test_mutated_output_revalidated(owned_graph, sql):
    before = copy.deepcopy(owned_graph.snapshot)
    with pytest.raises(PersistenceError):
        graph.transition(owned_graph.remote, lambda c: c.execute(sql), write=True)
    assert owned_graph.snapshot == before and owned_graph.replaces == 0


@pytest.mark.parametrize('sql', [
    'ATTACH DATABASE "/must-not-be-created.db" AS outside',
    'PRAGMA foreign_keys=OFF', 'PRAGMA query_only=OFF',
    'CREATE TABLE sessions(id TEXT)', 'SELECT * FROM sessions',
    'SELECT * FROM telegram_dm_topic_bindings', 'SELECT load_extension("outside")',
])
def test_outside_graph_sql_refuses(owned_graph, sql):
    with pytest.raises(PersistenceError):
        graph.transition(owned_graph.remote, lambda c: c.execute(sql), write=True)
    assert owned_graph.replaces == 0


@pytest.mark.parametrize('cancel', [RuntimeError, KeyboardInterrupt, SystemExit])
def test_rollback_and_close_on_baseexception(owned_graph, monkeypatch, cancel):
    original = sqlite3.connect
    seen = []

    def connect(path, *args, **kwargs):
        assert path == ':memory:'
        conn = original(path, *args, **kwargs)
        seen.append(conn)
        return conn
    monkeypatch.setattr(graph.sqlite3, 'connect', connect)
    before = copy.deepcopy(owned_graph.snapshot)

    def callback(conn):
        conn.execute("INSERT INTO state_meta VALUES('x','raw')")
        raise cancel('cancel')
    with pytest.raises(cancel):
        graph.transition(owned_graph.remote, callback, write=True)
    assert owned_graph.snapshot == before and owned_graph.replaces == 0
    assert len(seen) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        seen[0].execute('SELECT 1')
    assert graph.transition(owned_graph.remote, lambda c: 7, write=True) == 7


def test_memory_only_query_only_and_no_files(owned_graph, monkeypatch, tmp_path):
    original = sqlite3.connect
    paths = []

    def connect(path, *args, **kwargs):
        paths.append(path)
        conn = original(path, *args, **kwargs)
        return conn
    monkeypatch.setattr(graph.sqlite3, 'connect', connect)
    monkeypatch.chdir(tmp_path)
    before = list(tmp_path.iterdir())
    assert graph.transition(owned_graph.remote, lambda c: c.execute('SELECT 1').fetchone()[0], write=False) == 1
    with pytest.raises(PersistenceError):
        graph.transition(owned_graph.remote, lambda c: c.execute("INSERT INTO state_meta VALUES('x','raw')"), write=False)
    assert paths == [':memory:', ':memory:']
    assert list(tmp_path.iterdir()) == before
    assert owned_graph.replaces == 0