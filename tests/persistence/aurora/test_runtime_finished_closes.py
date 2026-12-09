"""Public typed runtime prune against a test-owned reducer HTTP oracle.

Server PostgreSQL locking/pagination is covered in CP; these retain the original
SQLite predicate comparisons and the public transport/no-replay boundary.
"""
import copy
import sqlite3
from pathlib import Path

import pytest

from persistence import ProfileScope
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import PersistenceError
from persistence.sqlite.authority._runtime_ends import _FINISHED_CLOSES_SQL
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.retirement import VIEWER_CLOSE_PREFIX
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE = sqlite3.connect
owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp


@pytest.fixture
def cp(owned_graph, monkeypatch):
    original_request = owned_graph.remote.transport.request

    def request(method, path, **kwargs):
        # Retain the old public API responses for behavioral base comparison:
        # logical viewer owner has no session, but receipt target does. The old
        # implementation incorrectly reads the former and leaves its close.
        if path == '/v1/coordination/runtime/latest':
            return {'epoch': 1, 'revision': 0, 'instance_id': 'owner'}
        if method == 'GET' and path.startswith('/v1/sessions/'):
            return None
        result = original_request(method, path, **kwargs)
        if path == '/v1/coordination/worker-graph/read':
            result.pop('observation', None)
        return result

    monkeypatch.setattr(owned_graph.remote.transport, 'request', request)
    owned_graph.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=1, instance_id='owner')]
    owned_graph.snapshot['observation'] = {'sessions': [dict(session_id='target', ended=True, end_reason='agent_close')],
                                           'pending_admissions': [], 'pending_workers': []}
    ctx = Context(owned_graph.remote.transport, ProfileScope(profile_dir=Path('/fixture'), name='renamed'),
                  False, coordination_owner=Owner('a'*32, '/fixture'))
    owned_graph.ctx = ctx
    owned_graph.runtime = AuroraRuntime(ctx)
    put(owned_graph, VIEWER_CLOSE_PREFIX+'logical', ' raw close \x00 nullable TEXT ')
    put(owned_graph, POLICY_PREFIX+'logical', ' {"entry":{"session_id":"target"},"opaque":[1,null]} ')
    return owned_graph


def put(cp, key, value):
    cp.snapshot['authority']['receipts'].append({'key': key, 'value': value})


def raw(cp):
    return copy.deepcopy(cp.snapshot['authority']['receipts'])


def oracle(cp):
    # SQL is an isolated TEST oracle only. The public production operation runs
    # while sqlite3.connect (including memory) is vetoed by isolated_cp.
    conn = _SQLITE(':memory:')
    try:
        conn.executescript('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT);'
                           'CREATE TABLE sessions(id TEXT PRIMARY KEY,ended_at REAL,end_reason TEXT);'
                           'CREATE TABLE session_admissions(target_session_id TEXT,status TEXT);'
                           'CREATE TABLE worker_executions(session_id TEXT,status TEXT);')
        conn.executemany('INSERT INTO state_meta VALUES(?,?)', [(r['key'], r['value']) for r in raw(cp)])
        obs = cp.snapshot['observation']
        conn.executemany('INSERT INTO sessions VALUES(?,?,?)', [(r['session_id'], 1 if r['ended'] else None, r['end_reason']) for r in obs['sessions']])
        conn.executemany('INSERT INTO session_admissions VALUES(?,?)', [(sid, 'unknown') for sid in obs['pending_admissions']])
        workers = [(sid, 'running') for sid in obs['pending_workers']]
        workers.extend((r['session_id'], r['status']) for r in cp.snapshot['workers']['executions'])
        conn.executemany('INSERT INTO worker_executions VALUES(?,?)', workers)
        start = len(VIEWER_CLOSE_PREFIX)+1
        count = conn.execute(_FINISHED_CLOSES_SQL, (POLICY_PREFIX, start, VIEWER_CLOSE_PREFIX+'%', start, start)).rowcount
        return count, [{'key': key, 'value': value} for key, value in conn.execute('SELECT key,value FROM state_meta ORDER BY rowid')]
    finally:
        conn.close()


def compare(cp):
    expected, rows = oracle(cp)
    assert cp.runtime.forget_finished_viewer_closes(1) == expected
    assert raw(cp) == rows
    assert cp.reads == cp.replaces == 1
    assert [path for path, _ in cp.requests] == [
        '/v1/coordination/worker-graph/session-observation/forget-finished']
    assert cp.snapshot['revisions'] == dict.fromkeys(helpers.DOMAINS, 1)


@pytest.mark.parametrize('receipt', [
    ' {"entry":{"session_id":"target"},"opaque":[1,null]} ',
    '{"entry":{"session_id":"target","session_id":"wrong"}}',
    '{"entry":{"session_id":"target"},"entry":{"session_id":"wrong"}}',
    '{"entry":{"session_id":"target"}}\x00trailing raw TEXT',
    '{malformed', '{entry:{session_id:"target"}}', '{"entry":null}',
    '{"entry":"target"}', '{"entry":{"session_id":null}}', None,
])
def test_public_prune_exact_json1_receipt_selection(cp, receipt):
    cp.snapshot['authority']['receipts'][1]['value'] = receipt
    compare(cp)


@pytest.mark.parametrize('target,receipt', [
    ('12', '{"entry":{"session_id":12}}'), ('1.0', '{"entry":{"session_id":1.0}}'),
    ('1', '{"entry":{"session_id":true}}'), ('[1,2]', '{"entry":{"session_id":[1, 2]}}'),
])
def test_sql_text_affinity_of_receipt_target(cp, target, receipt):
    cp.snapshot['observation']['sessions'][0]['session_id'] = target
    cp.snapshot['authority']['receipts'][1]['value'] = receipt
    compare(cp)


@pytest.mark.parametrize('kind', ['running', 'missing', 'compression', 'pending_admission', 'logical_worker',
                                  'target_worker', 'coord_worker', 'terminal_worker', 'unrelated_busy'])
def test_real_session_and_both_original_worker_sources_gate_prune(cp, kind):
    obs = cp.snapshot['observation']
    updates = {
        'running': lambda: obs['sessions'][0].update(ended=False),
        'missing': lambda: obs.update(sessions=[]),
        'compression': lambda: obs['sessions'][0].update(end_reason='compression'),
        'pending_admission': lambda: obs.update(pending_admissions=['logical']),
        'logical_worker': lambda: obs.update(pending_workers=['logical']),
        'target_worker': lambda: obs.update(pending_workers=['target']),
        'unrelated_busy': lambda: obs.update(pending_workers=['other']),
        'coord_worker': lambda: cp.snapshot['workers'].update(executions=[helpers.execution(sid='logical', status='unknown')]),
        'terminal_worker': lambda: cp.snapshot['workers'].update(executions=[helpers.execution(sid='logical', status='terminal')]),
    }
    updates[kind]()
    compare(cp)


@pytest.mark.parametrize('key', [VIEWER_CLOSE_PREFIX.upper()+'logical', VIEWER_CLOSE_PREFIX.replace('_', '?')+'logical',
                                VIEWER_CLOSE_PREFIX+'logical\x00ignored'])
def test_original_like_and_substr_semantics_do_not_rewrite_raw_keys(cp, key):
    cp.snapshot['authority']['receipts'][0]['key'] = key
    compare(cp)


def test_server_observes_fresh_cut_under_its_own_locks_without_client_replay(cp):
    def competing(state, body):
        if state.replaces == 1:
            state.snapshot['revisions']['workers'] += 1
            state.snapshot['observation']['sessions'][0]['ended'] = False
    cp.before_replace = competing
    assert cp.runtime.forget_finished_viewer_closes(1) == 0
    assert cp.reads == cp.replaces == 1
    assert raw(cp)[0]['key'] == VIEWER_CLOSE_PREFIX+'logical'


@pytest.mark.parametrize('status,payload', [(0, None), (503, {'error': 'unavailable'}),
                                          (200, {}), (200, {'revisions': dict.fromkeys(helpers.DOMAINS, 9)})])
def test_unknown_write_outcome_never_replays_or_uses_local_fallback(cp, status, payload):
    cp.replace_reply = (status, payload)
    with pytest.raises(PersistenceError):
        cp.runtime.forget_finished_viewer_closes(1)
    assert cp.reads == cp.replaces == 1


@pytest.mark.parametrize('status,reason', [(409, 'storage_unavailable'), (409, 'owner_mismatch'), (503, 'unavailable')])
def test_refused_read_never_prunes_or_falls_back(cp, status, reason):
    cp.read_reply = (status, {'detail': {'reason': reason}})
    before = raw(cp)
    with pytest.raises(PersistenceError):
        cp.runtime.forget_finished_viewer_closes(1)
    assert cp.reads == 1 and cp.replaces == 0 and raw(cp) == before


def test_stale_epoch_readonly_closed_and_dead_cp(cp, tmp_path, monkeypatch):
    with pytest.raises(PersistenceError):
        cp.runtime.forget_finished_viewer_closes(2)
    assert cp.replaces == 1  # typed command reached the server and refused
    readonly = AuroraRuntime(Context(cp.ctx.transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner))
    before = len(cp.requests)
    with pytest.raises(PersistenceError):
        readonly.forget_finished_viewer_closes(1)
    assert len(cp.requests) == before
    cp.ctx.transport.close()
    with pytest.raises(PersistenceError):
        cp.runtime.forget_finished_viewer_closes(1)
    monkeypatch.setenv('HERMES_AURORA_CP_TOKEN', 'isolated-dead-cp-token')
    transport = AuroraTransport(base_url='http://127.0.0.1:4', timeout=.1)
    runtime = AuroraRuntime(Context(transport, ProfileScope(profile_dir=tmp_path, name='label'), False,
                                   coordination_owner=Owner('a'*32, str(tmp_path))))
    before = set(tmp_path.rglob('*'))
    try:
        with pytest.raises(PersistenceError):
            runtime.forget_finished_viewer_closes(1)
        assert set(tmp_path.rglob('*')) == before
    finally:
        transport.close()


@pytest.mark.parametrize('bad', [None, {}, {'sessions': [], 'pending_admissions': [], 'pending_workers': [1]},
                               {'sessions': [{'session_id': 'target', 'ended': 1, 'end_reason': None}],
                                'pending_admissions': [], 'pending_workers': []}])
def test_malformed_observation_is_not_treated_as_empty(cp, bad):
    cp.snapshot['observation'] = bad
    before = raw(cp)
    with pytest.raises(PersistenceError):
        cp.runtime.forget_finished_viewer_closes(1)
    assert cp.reads == cp.replaces == 1
    assert raw(cp) == before and set(cp.snapshot['revisions'].values()) == {0}
