"""Whole public deferred acceptance: original slot/receipt, target cut, SQL veto."""
import copy
import json
import sqlite3
from pathlib import Path

import pytest

from persistence import ProfileScope
from persistence.authority.runtime import DeferredPick
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime
from persistence.aurora._transport import AuroraTransport
from persistence.aurora.coordination_cp.transaction import Owner
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests._fixtures.persistence_sqlite.authority import _runtime_picks as legacy
from tests.persistence.aurora import test_cp_pure_transactions as pure
from tests.persistence.aurora import worker_graph_helpers as helpers

_SQLITE = sqlite3.connect
owned_graph = helpers.owned_graph
isolated_cp = pure.isolated_cp


@pytest.fixture
def cp(owned_graph, monkeypatch):
    owned_graph.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=1, instance_id='owner')]
    owned_graph.snapshot['observation'] = dict(session_id='sid', state='owned', revision=7, generation=3)
    ctx = Context(owned_graph.remote.transport, ProfileScope(profile_dir=Path('/fixture'), name='renamed'),
                  False, coordination_owner=Owner('a'*32, '/fixture'))
    owned_graph.runtime = AuroraRuntime(ctx)
    owned_graph.ctx = ctx
    original = ctx.transport.request
    def request(method, path, **kwargs):
        if path.endswith('/runtime/latest'):
            return dict(epoch=1, revision=0, instance_id='owner')
        if method == 'PATCH' and path == '/v1/sessions/sid':
            return {}
        if path == '/v1/coordination/worker-graph/read':
            result = original(method, path, **kwargs)
            result.pop('observation', None)
            return result
        return original(method, path, **kwargs)
    monkeypatch.setattr(ctx.transport, 'request', request)
    # Behavioral BASE comparison supplies the existing target's actual facts;
    # the old method's wrong slot/receipt semantics, not fixture routing, fail.
    monkeypatch.setattr(owned_graph.runtime, '_raw_meta', lambda sid: (dict(runtime_revision=7, runtime_generation=3), {}))
    return owned_graph


def rows(cp):
    return copy.deepcopy(cp.snapshot['authority']['receipts'])


def put(cp, key, value):
    cp.snapshot['authority']['receipts'].append(dict(key=key, value=value))


def pick(operation='model', **kw):
    return DeferredPick(operation=operation, principal_id='u', request_id='request',
                        payload=kw.pop('payload', {'model': 'new'} if operation == 'model' else {'effort': 'high'}), **kw)


def apply(cp, p=None, *, key='request-key', digest='digest', epoch=1):
    return cp.runtime.defer_model_pick(epoch, key=key, digest=digest, session_id='sid', pick=p or pick())


class Oracle:
    def __init__(self, cp):
        self.conn = _SQLITE(':memory:')
        self.conn.executescript('CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT);'
                               'CREATE TABLE runtime_epoch(singleton INTEGER PRIMARY KEY,epoch INTEGER);'
                               'INSERT INTO runtime_epoch VALUES(1,1);'
                               'CREATE TABLE sessions(id TEXT PRIMARY KEY,runtime_revision INTEGER,runtime_generation INTEGER);'
                               "INSERT INTO sessions VALUES('sid',7,3);")
        self.conn.executemany('INSERT INTO state_meta VALUES(?,?)', [(r['key'], r['value']) for r in rows(cp)])
        self.conn.commit()
    def _execute_write(self, fn):
        with self.conn:
            return fn(self.conn)


def compare(cp, p):
    oracle = Oracle(cp)
    try:
        expected = legacy.defer_pick(oracle, epoch=1, key='request-key', digest='digest', session_id='sid',
                                     operation=p.operation, principal_id=p.principal_id, request_id=p.request_id,
                                     payload=dict(p.payload), shown=p.shown)
        assert apply(cp, p) == expected
        assert rows(cp) == [dict(key=k, value=v) for k, v in oracle.conn.execute('SELECT key,value FROM state_meta ORDER BY rowid')]
    finally:
        oracle.conn.close()
    assert cp.reads == cp.replaces == 1
    assert [path for path, _ in cp.requests] == ['/v1/coordination/worker-graph/pick-observation/read',
                                                '/v1/coordination/worker-graph/pick-observation/replace']
    assert all(body['session_id'] == 'sid' for _, body in cp.requests)


@pytest.mark.parametrize('operation,payload,shown', [
    ('model', {'model': 'new'}, None), ('model', {'model': 'new'}, 'configured'),
    ('model', {'model': 'new'}, ''), ('model', {'model': 'new', 'reasoning': 'none'}, None),
    ('model', {'model': 'new', 'reasoning': 'low'}, None), ('reasoning', {'effort': 'high'}, None),
])
@pytest.mark.parametrize('old', [None, '{"payload":{"model":"old","reasoning":"low"},"reasoning":{"payload":{"effort":"old"}}}',
                               '{"payload":{"model":"raw\\u0000TEXT","nullable":null}}'])
def test_public_defer_matches_complete_original_receipt_and_slot(cp, operation, payload, shown, old):
    if old is not None:
        put(cp, legacy.DEFERRED_PICK_PREFIX+'sid', old)
    put(cp, 'untouched\x00key', ' literal \x00 nullable TEXT ')
    compare(cp, pick(operation, payload=payload, shown=shown))


@pytest.mark.parametrize('state', ['missing', 'foreign'])
def test_exact_retry_returns_original_receipt_before_target_and_never_overwrites_newer_slot(cp, state):
    expected = apply(cp)
    cp.snapshot['observation'].update(state=state, revision=None, generation=None)
    stored = next(r for r in cp.snapshot['authority']['receipts'] if r['key'] == legacy.DEFERRED_PICK_PREFIX+'sid')
    stored['value'] = '{"newer":"must stay"}'
    failure = None
    actual = None
    try:
        actual = apply(cp)
    except PersistenceError as exc:
        failure = exc
    assert failure is None, str(failure)
    assert actual == expected
    assert stored['value'] == '{"newer":"must stay"}'
    assert next(r for r in rows(cp) if r['key'] == stored['key'])['value'] == stored['value']


@pytest.mark.parametrize('state,reason', [('missing', 'not_found'), ('foreign', 'owner_mismatch')])
def test_unseen_request_requires_actual_owned_target(cp, state, reason):
    cp.snapshot['observation'].update(state=state, revision=None, generation=None)
    with pytest.raises(AuthorityRefusal) as caught:
        apply(cp)
    assert caught.value.reason == reason and cp.replaces == 0
    assert rows(cp) == []


def test_digest_conflict_and_epoch_precede_replay_and_publish_nothing(cp):
    apply(cp)
    before = copy.deepcopy(cp.snapshot)
    for args, reason in [({'digest': 'changed'}, 'admission_conflict'), ({'epoch': 2}, 'stale_epoch')]:
        with pytest.raises(AuthorityRefusal) as caught:
            apply(cp, **args)
        assert caught.value.reason == reason
        assert cp.snapshot == before


def test_proven_conflict_recomputes_slot_and_target_versions_from_new_cut(cp):
    def competing(state, body):
        if state.replaces == 1:
            state.snapshot['revisions']['authority'] += 1
            state.snapshot['observation'].update(revision=8, generation=4)
            put(state, legacy.DEFERRED_PICK_PREFIX+'sid', '{"reasoning":{"fresh":true}}')
    cp.before_replace = competing
    result = apply(cp)
    assert result['revision'] == 8 and result['execution_generation'] == 4
    slot = json.loads(next(r['value'] for r in rows(cp) if r['key'] == legacy.DEFERRED_PICK_PREFIX+'sid'))
    assert slot['reasoning'] == {'fresh': True}
    assert cp.reads == cp.replaces == 2


@pytest.mark.parametrize('status,payload', [(0, b''), (503, {'detail': 'unknown'}), (200, {}),
                                          (409, {'detail': {'reason': 'storage_unavailable'}}),
                                          (422, {'detail': {'reason': 'revision_conflict'}})])
def test_unknown_postcommit_outcome_is_not_replayed_or_local_fallback(cp, status, payload):
    cp.replace_reply = status, payload
    with pytest.raises(PersistenceError):
        apply(cp)
    assert cp.reads == cp.replaces == 1
    assert len(rows(cp)) == 2


@pytest.mark.parametrize('observation', [dict(session_id='sid', state='owned', revision=True, generation=0),
    dict(session_id='sid', state='owned', revision=1, generation=None),
    dict(session_id='sid', state='foreign', revision=1, generation=1),
    dict(session_id='other', state='owned', revision=1, generation=1)])
def test_malformed_or_wrong_target_cut_refuses_before_any_write(cp, observation):
    cp.snapshot['observation'] = observation
    with pytest.raises(PersistenceError):
        apply(cp)
    assert cp.replaces == 0


def test_readonly_closed_and_dead_cp_never_touch_sqlite_including_memory(cp):
    readonly = AuroraRuntime(Context(cp.ctx.transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner))
    with pytest.raises(PersistenceError):
        readonly.defer_model_pick(1, key='k', digest='d', session_id='sid', pick=pick())
    assert cp.requests == []
    transport = AuroraTransport(base_url='http://127.0.0.1:4')
    dead = AuroraRuntime(Context(transport, cp.ctx.scope, False, coordination_owner=cp.ctx.coordination_owner))
    try:
        with pytest.raises(PersistenceError):
            dead.defer_model_pick(1, key='k', digest='d', session_id='sid', pick=pick())
    finally:
        transport.close()
    cp.ctx.transport.close()
    with pytest.raises(PersistenceError):
        apply(cp)

@pytest.mark.parametrize('payload', [{'model': 'raw\x00TEXT'}, {'model': 'lone\ud800'}, {'model': 'split\ud83c\udf0a'}])
def test_payload_codec_and_result_receipt_preserve_original_text_contract(cp, payload):
    compare(cp, pick(payload=payload))


@pytest.mark.parametrize('value', ['{"digest":"digest","result":null}', '{broken', '[]'])
def test_unusable_existing_receipt_does_not_overwrite_slot_or_receipt(cp, value):
    put(cp, 'request-key', value)
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises((PersistenceError, ValueError, TypeError)):
        apply(cp)
    assert cp.snapshot == before and cp.replaces == 0


def test_request_key_slot_collision_rolls_back_every_proposed_raw_write(cp):
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises(PersistenceError):
        apply(cp, key=legacy.DEFERRED_PICK_PREFIX+'sid')
    assert cp.snapshot == before and cp.replaces == 0


@pytest.mark.parametrize('status', [409, 503])
def test_unprovisioned_or_dead_cp_read_never_returns_empty_or_local(cp, status):
    cp.read_reply = status, {'detail': {'reason': 'storage_unavailable'}}
    with pytest.raises(PersistenceError):
        apply(cp)
    assert cp.reads == 1 and cp.replaces == 0 and rows(cp) == []

@pytest.mark.parametrize('guard', ['epoch', 'digest', 'collision'])
def test_refusal_is_an_asserted_no_false_success_no_publication_boundary(cp, guard):
    args = {}
    if guard == 'digest':
        apply(cp)
        args = {'digest': 'different'}
    elif guard == 'epoch':
        args = {'epoch': 2}
    else:
        args = {'key': legacy.DEFERRED_PICK_PREFIX+'sid'}
    before = copy.deepcopy(cp.snapshot)
    refusal = None
    try:
        apply(cp, **args)
    except PersistenceError as exc:
        refusal = exc
    assert refusal is not None, 'Guard returned false success'
    assert cp.snapshot == before, 'Refused operation published partial slot or receipt'
