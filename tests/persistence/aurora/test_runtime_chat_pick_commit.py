"""Public original chat commit: complete receipt, exact fences, no SQL fallback."""
import copy
import json

import pytest

from persistence.authority.runtime import ChatPickParams
from persistence.aurora._base import Context
from persistence.aurora._runtime import AuroraRuntime
from persistence.core.errors import AuthorityRefusal, PersistenceError
from tests.persistence.aurora import test_runtime_chat_pick_prepare as preparation
from tests.persistence.aurora import test_runtime_deferred_acceptance as acceptance

owned_graph = preparation.owned_graph
isolated_cp = preparation.isolated_cp


@pytest.fixture
def cp(owned_graph, monkeypatch):
    owned_graph.snapshot['authority']['epochs'] = [dict(singleton=1, epoch=1, instance_id='owner')]
    owned_graph.snapshot['observation'] = dict(session_id='sid', state='owned', revision=7, generation=3)
    ctx = Context(owned_graph.remote.transport, acceptance.ProfileScope(profile_dir=acceptance.Path('/fixture'), name='renamed'),
                  False, coordination_owner=acceptance.Owner('a'*32, '/fixture'))
    owned_graph.runtime = AuroraRuntime(ctx)
    owned_graph.ctx = ctx
    original = ctx.transport.request
    def request(method, path, **kwargs):
        if path == '/v1/sessions/sid/mutate':
            # Baseline's pre-existing mutate response: do not make behavioral RED a 404/setup failure.
            return {'revision': 8, 'execution_generation': 4}
        return original(method, path, **kwargs)
    monkeypatch.setattr(ctx.transport, 'request', request)
    return owned_graph


def apply(cp, *, epoch=1, digest='digest', result=None, params=None):
    return cp.runtime.commit_chat_pick(epoch, key='request-key', digest=digest, session_id='sid',
        params=params or ChatPickParams('request', 'model', {'model': 'new'}, 7, 3),
        result={'session_id': 'sid', 'operation': 'model', 'raw': 'literal\x00TEXT', 'nullable': None} if result is None else result)


def test_original_revision_and_raw_receipt_are_one_command_without_generation_bump(cp):
    result = apply(cp)
    assert result == {'session_id': 'sid', 'operation': 'model', 'raw': 'literal\x00TEXT', 'nullable': None, 'revision': 8}
    assert cp.snapshot['observation'] == dict(session_id='sid', state='owned', revision=8, generation=3)
    assert json.loads(cp.snapshot['authority']['receipts'][0]['value']) == {'digest': 'digest', 'result': result}
    assert cp.reads == cp.replaces == 1
    assert [p for p, _ in cp.requests] == ['/v1/coordination/worker-graph/pick-observation/read', '/v1/coordination/worker-graph/pick-observation/commit']


@pytest.mark.parametrize('state', ['owned', 'missing', 'foreign'])
def test_exact_retry_returns_original_result_before_target_and_does_not_increment_any_clock(cp, state):
    expected = apply(cp)
    cp.snapshot['observation'].update(state=state, revision=9 if state == 'owned' else None,
                                    generation=10 if state == 'owned' else None)
    before = copy.deepcopy(cp.snapshot)
    actual = apply(cp, result={'new': 'never replace original'})
    assert actual == expected and cp.snapshot == before
    assert cp.reads == 2 and cp.replaces == 1


@pytest.mark.parametrize('change,reason', [('epoch', 'stale_epoch'), ('digest', 'admission_conflict'),
    ('revision', 'revision_conflict'), ('generation', 'stale_generation'), ('missing', 'not_found'), ('foreign', 'owner_mismatch')])
def test_refusals_are_asserted_no_false_success_no_partial_receipt(cp, change, reason):
    kwargs = {}
    if change == 'epoch':
        kwargs['epoch'] = 2
    elif change == 'digest':
        acceptance.put(cp, 'request-key', '{"digest":"different","result":{}}')
    elif change in ('revision', 'generation'):
        cp.snapshot['observation'][change] += 1
    else:
        cp.snapshot['observation'].update(state=change, revision=None, generation=None)
    before = copy.deepcopy(cp.snapshot)
    refusal = None
    try:
        apply(cp, **kwargs)
    except PersistenceError as exc:
        refusal = exc
    assert isinstance(refusal, AuthorityRefusal) and refusal.reason == reason
    assert cp.snapshot == before and cp.replaces == 0


@pytest.mark.parametrize('value', ['{"digest":"digest","result":null}', '{broken', '[]'])
def test_existing_unusable_receipt_never_gets_overwritten(cp, value):
    acceptance.put(cp, 'request-key', value)
    before = copy.deepcopy(cp.snapshot)
    with pytest.raises((PersistenceError, ValueError, TypeError)):
        apply(cp)
    assert cp.snapshot == before and cp.replaces == 0


@pytest.mark.parametrize('status,payload', [(0, b''), (503, {'detail': 'unknown'}), (200, {}),
    (409, {'detail': {'reason': 'storage_unavailable'}}), (422, {'detail': {'reason': 'revision_conflict'}}),
    (200, {'revisions': dict.fromkeys(('metadata', 'authority', 'ledger', 'workers'), 1), 'session_revision': True})])
def test_unknown_outcome_is_never_replayed_or_substituted(cp, status, payload):
    cp.replace_reply = status, payload
    refusal = None
    try:
        apply(cp)
    except PersistenceError as exc:
        refusal = exc
    assert refusal is not None, 'Unknown outcome was hidden by replay or false success'
    assert cp.reads == cp.replaces == 1 and cp.snapshot['observation']['revision'] == 8
    assert len(cp.snapshot['authority']['receipts']) == 1


@pytest.mark.parametrize('domain', ['metadata', 'authority', 'ledger', 'workers'])
def test_proven_graph_conflict_recomputes_from_fresh_snapshot(cp, domain):
    def competing(state, body):
        if state.replaces == 1:
            state.snapshot['revisions'][domain] += 1
            acceptance.put(state, 'unrelated', ' literal TEXT ')
    cp.before_replace = competing
    assert apply(cp)['revision'] == 8
    assert cp.reads == cp.replaces == 2
    assert cp.snapshot['authority']['receipts'][0] == {'key': 'unrelated', 'value': ' literal TEXT '}


def test_original_session_conflict_retries_read_but_never_commits_stale_pick(cp):
    def competing(state, body):
        state.snapshot['observation']['revision'] = 9
    cp.before_replace = competing
    with pytest.raises(AuthorityRefusal) as caught:
        apply(cp)
    assert caught.value.reason == 'revision_conflict'
    assert cp.reads == 2 and cp.replaces == 1 and cp.snapshot['authority']['receipts'] == []


@pytest.mark.parametrize('status', [409, 503])
def test_unprovisioned_read_is_not_empty_success(cp, status):
    cp.read_reply = status, {'detail': {'reason': 'storage_unavailable'}}
    with pytest.raises(PersistenceError):
        apply(cp)
    assert cp.reads == 1 and cp.replaces == 0


def test_readonly_commit_is_refused_before_any_transport(cp):
    cp.runtime = AuroraRuntime(Context(cp.ctx.transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner))
    with pytest.raises(PersistenceError):
        apply(cp)
    assert cp.requests == []


@pytest.mark.parametrize('result', [{}, {'revision': -7, 'nullable': None}, {'text': 'raw\x00TEXT'},
                                  {'text': 'lone\ud800'}, {'text': 'pair\ud83c\udf0a'}, {'nested': [True, 2, {'a': 'b'}]}])
def test_complete_original_sqlite_receipt_and_revision_oracle(cp, result):
    oracle = acceptance.Oracle(cp)
    oracle.conn.row_factory = acceptance.sqlite3.Row
    try:
        expected = acceptance.legacy.commit_chat_pick(oracle, epoch=1, key='request-key', digest='digest', session_id='sid',
            params={'expected_revision': 7, 'expected_generation': 3}, result=result)
        assert apply(cp, result=result) == expected
        assert cp.snapshot['authority']['receipts'] == [dict(key=r['key'], value=r['value']) for r in oracle.conn.execute('SELECT key,value FROM state_meta ORDER BY rowid')]
        row = oracle.conn.execute('SELECT runtime_revision,runtime_generation FROM sessions').fetchone()
        assert (cp.snapshot['observation']['revision'], cp.snapshot['observation']['generation']) == tuple(row)
    finally:
        oracle.conn.close()


def test_dead_and_closed_cp_commit_never_touches_sqlite_including_memory(cp):
    transport = acceptance.AuroraTransport(base_url='http://127.0.0.1:4')
    cp.runtime = AuroraRuntime(Context(transport, cp.ctx.scope, False, coordination_owner=cp.ctx.coordination_owner))
    try:
        with pytest.raises(PersistenceError):
            apply(cp)
    finally:
        transport.close()
    with pytest.raises(PersistenceError):
        apply(cp)
