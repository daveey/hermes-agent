"""Original boot SQL oracle against the public SQL-free physical binding read."""
import copy
import json
import sqlite3
from pathlib import Path

import pytest

from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora.coordination_cp.bindings import CPBindings
from persistence.aurora.coordination_cp.transaction import CoordinationClient, GraphTransaction, Owner
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.authority._local import _BOOT_RECEIPTS_SQL
from tests._fixtures.persistence_sqlite._schema_ddl import local_policy_target_expr
from persistence.authority.metadata_keys import POLICY_PREFIX
from persistence.authority.metadata_keys import VIEWER_CLOSE_PREFIX
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE = sqlite3.connect
owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp


@pytest.fixture
def cp(owned_graph, monkeypatch):
    state = owned_graph
    original = state.remote.transport.request
    state.boot = dict(receipts=[], sessions=[], pending_admissions=[])

    def request(method, path, **kwargs):
        result = original(method, path, **kwargs)
        if path == '/v1/coordination/runtime/boot/read' and state.read_reply is None:
            return copy.deepcopy(state.boot)
        return result

    monkeypatch.setattr(state.remote.transport, 'request', request)
    client = CoordinationClient(state.remote.transport, Owner('a'*32, '/fixture'))
    state.transaction = GraphTransaction(client, read_only=False)
    ctx = Context(state.remote.transport, ProfileScope(profile_dir=Path('/fixture'), name='renamed-label'),
                  False, coordination_owner=client.owner)
    state.bindings = CPBindings(state.transaction, ctx)
    put(state, POLICY_PREFIX+'logical', '{"entry":{"session_id":"target"}}')
    state.boot['sessions'] = [dict(session_id='target', ended=True, end_reason='agent_close')]
    # A stale coordination target must not replace the actual session facts.
    state.snapshot['authority']['targets'] = [dict(session_id='target', owner_id='logical', source='cli',
        route='route', title=None, parent_session_id=None, started_at=1., ended_at=None, end_reason=None)]
    return state


def put(cp, key, value):
    cp.boot['receipts'].append(dict(key=key, value=value))
    cp.snapshot['authority']['receipts'].append(dict(key=key, value=value))


def oracle(cp):
    conn = _SQLITE(':memory:')
    try:
        conn.executescript('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT);'
                           'CREATE TABLE sessions(id TEXT PRIMARY KEY,ended_at REAL,end_reason TEXT);'
                           'CREATE TABLE session_admissions(target_session_id TEXT,status TEXT);')
        conn.execute(f"CREATE INDEX policy ON state_meta(key,{local_policy_target_expr()}) WHERE key GLOB '{POLICY_PREFIX}*'")
        conn.executemany('INSERT INTO state_meta VALUES(?,?)', [(r['key'], r['value']) for r in cp.boot['receipts']])
        conn.executemany('INSERT INTO sessions VALUES(?,?,?)', [(r['session_id'], 0. if r['ended'] else None, r['end_reason']) for r in cp.boot['sessions']])
        conn.executemany('INSERT INTO session_admissions VALUES(?,?)', [(sid, 'unknown') for sid in cp.boot['pending_admissions']])
        start = len(POLICY_PREFIX)+1
        return [r[0][len(POLICY_PREFIX):] for r in conn.execute(_BOOT_RECEIPTS_SQL, (start, VIEWER_CLOSE_PREFIX, start))]
    finally:
        conn.close()


def compare(cp):
    expected = oracle(cp)
    before = copy.deepcopy(cp.boot)
    assert cp.bindings.boot_session_ids() == expected
    assert cp.boot == before
    assert cp.reads == 1 and cp.replaces == 0
    assert [p for p, _ in cp.requests] == ['/v1/coordination/runtime/boot/read']
    assert cp.snapshot['revisions'] == dict.fromkeys(helpers.DOMAINS, 0)


@pytest.mark.parametrize('kind', ['ended', 'running', 'missing', 'compression', 'null_reason', 'pending', 'close', 'unrelated_pending'])
def test_original_boot_predicate_real_sessions_not_binding_targets(cp, kind):
    changes = {
        'ended': lambda: None,
        'running': lambda: cp.boot['sessions'][0].update(ended=False),
        'missing': lambda: cp.boot.update(sessions=[]),
        'compression': lambda: cp.boot['sessions'][0].update(end_reason='compression'),
        'null_reason': lambda: cp.boot['sessions'][0].update(end_reason=None),
        'pending': lambda: cp.boot.update(pending_admissions=['logical']),
        'unrelated_pending': lambda: cp.boot.update(pending_admissions=['other']),
        'close': lambda: put(cp, VIEWER_CLOSE_PREFIX+'logical', None),
    }
    changes[kind]()
    compare(cp)


@pytest.mark.parametrize('raw', [None, '', '{malformed', '{entry:{session_id:"target"}}',
    '{"entry":{"session_id":"target"}}\x00ignored', '{"entry":{"session_id":"missing","session_id":"target"}}',
    '{"entry":{"session_id":"target"},"entry":{"session_id":"missing"}}', '{"entry":null}',
    '{"entry": "{\\"session_id\\":\\"target\\"}"}', '{"entry":[{"session_id":"target"}]}',
    '{"entry":{"session_id":12}}', '{"entry":{"session_id":true}}', '{"entry":{"session_id":[1, 2]}}'])
def test_json1_valid_guard_first_duplicate_and_raw_text(cp, raw):
    cp.boot['receipts'][0]['value'] = raw
    cp.snapshot['authority']['receipts'][0]['value'] = raw
    cp.boot['sessions'] += [dict(session_id=sid, ended=True, end_reason='done') for sid in ('12', '1', '[1,2]')]
    compare(cp)


@pytest.mark.parametrize('suffix', ['z', '', 'a\x00tail', '🌊', 'P_%\\literal'])
@pytest.mark.parametrize('pending', [False, True])
def test_binary_key_order_literal_suffix_and_sql_substr_nul(cp, suffix, pending):
    cp.boot['receipts'] = []
    cp.snapshot['authority']['receipts'] = []
    put(cp, POLICY_PREFIX+suffix, '{"entry":{"session_id":"target"}}')
    put(cp, POLICY_PREFIX+'b', None)
    put(cp, POLICY_PREFIX+'A', None)
    put(cp, POLICY_PREFIX.upper()+'wrong-case', None)
    put(cp, 'not-a-policy', None)
    if pending:
        cp.boot['pending_admissions'] = [suffix.split('\x00', 1)[0]]
    compare(cp)


@pytest.mark.parametrize('status,reason', [(409, 'storage_unavailable'), (409, 'owner_mismatch'), (503, 'unavailable')])
def test_refused_read_never_initializes_falls_back_or_replays(cp, status, reason):
    cp.read_reply = (status, {'detail': {'reason': reason}})
    with pytest.raises(PersistenceError):
        cp.bindings.boot_session_ids()
    assert cp.reads == 1 and cp.replaces == 0


def test_readonly_and_closed_handle(cp):
    cp.transaction.read_only = True
    compare(cp)
    cp.transaction.close()
    count = len(cp.requests)
    with pytest.raises(PersistenceError):
        cp.bindings.boot_session_ids()
    assert len(cp.requests) == count


@pytest.mark.parametrize('bad', [None, {}, {'receipts': [], 'sessions': [], 'pending_admissions': [1]},
    {'receipts': [{'key': 'x', 'value': 3}], 'sessions': [], 'pending_admissions': []},
    {'receipts': [], 'sessions': [{'session_id': 'x', 'ended': 1, 'end_reason': None}], 'pending_admissions': []}])
def test_malformed_snapshot_is_not_empty_success(cp, monkeypatch, bad):
    monkeypatch.setattr(cp.remote.transport, 'request', lambda *a, **kw: copy.deepcopy(bad))
    with pytest.raises(PersistenceError):
        cp.bindings.boot_session_ids()
