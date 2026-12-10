"""Original receipt policy picks through the public physical runtime, never session metadata."""
import copy
import json

import pytest

from persistence.aurora._runtime import AuroraRuntime
from persistence.aurora._sessions import AuroraSessions
from persistence.aurora._base import Context
from persistence.aurora._transport import AuroraTransport
from persistence.core.errors import PersistenceError
from tests._fixtures.persistence_sqlite.authority import _runtime_picks as original
from persistence.authority.metadata_keys import POLICY_PREFIX
from tests.persistence.aurora import test_runtime_coordination_state as state

cp = state.cp
owned_graph = state.owned_graph
isolated_cp = state.isolated_cp


@pytest.fixture(autouse=True)
def decoy(monkeypatch):
    # Base reaches a valid but deliberately different session projection.
    monkeypatch.setattr(AuroraSessions, '_fetch', lambda *a: ({'metadata': {'policy_picks': ['decoy']}}, ()))


def put(cp, key, value):
    state.put(cp, key, value if isinstance(value, str) else json.dumps(value))


def receipt(cp, key, **result):
    put(cp, 'gateway.mutation.v1.'+key, {'result': result})


def compare(cp, sid='sid'):
    before = copy.deepcopy(cp.snapshot)
    oracle = state.Oracle(cp.snapshot)
    try:
        expected = original.policy_picks(oracle, sid)
    finally:
        oracle.conn.close()
    actual = cp.runtime.policy_picks(sid)
    assert actual == expected
    assert cp.snapshot == before and cp.replaces == 0 and cp.reads == 1
    pages = sum(max(1, (len(rows)+255)//256) for domain, member in before.items()
                if domain != 'revisions' for rows in member.values())
    assert [p for p, _ in cp.requests] == ['/v1/coordination/worker-graph/pages'] + ['/v1/coordination/worker-graph/page'] * pages
    return actual


def test_absent_session_receipts_do_not_come_from_session_metadata(cp):
    assert compare(cp) == set()


@pytest.mark.parametrize('operation', ['model', 'reasoning', 'workspace', 'branch', 'compress', None, 1, ['model']])
@pytest.mark.parametrize('status', [None, '', 'deferred', 'done', 1])
def test_original_operation_and_deferred_filters(cp, operation, status):
    receipt(cp, 'pick', session_id='sid', operation=operation, status=status, revision=9)
    compare(cp)


@pytest.mark.parametrize('sid', ['sid', 'sid\x00suffix', 'SID', '', 'other'])
def test_session_id_exact_comparison_not_like_or_prefix(cp, sid):
    receipt(cp, 'pick', session_id='sid', operation='model', revision=1)
    receipt(cp, 'suffix', session_id='sid\x00suffix', operation='workspace', revision=2)
    compare(cp, sid)


@pytest.mark.parametrize('raw', [
    '{"result":{"operation":"model","session_id":"sid","operation":"workspace"}}',
    '{"result":{"operation":"model","session_id":"sid"}}\x00discarded',
    '{result:{operation:"model",session_id:"sid"}}',
    'not json', 'null', '[]', 'true',
    '{"result":"{\\"operation\\":\\"model\\"}"}',
])
def test_json1_strict_valid_duplicate_and_nul_evaluation(cp, raw):
    put(cp, 'gateway.mutation.v1.pick', raw)
    compare(cp)


def test_namespace_case_and_nul_key_evaluation(cp):
    for key, operation in [('gateway.mutation.v1.pick\x00suffix', 'model'),
                           ('GATEWAY.mutation.v1.pick', 'reasoning'),
                           ('gatewayXmutation.v1.pick', 'workspace')]:
        put(cp, key, {'result': {'session_id': 'sid', 'operation': operation}})
    compare(cp)


@pytest.mark.parametrize('saved', [{'picks': ['model', 'custom']}, {'picks': []}, {'picks': 'xy'}, {'picks': {'workspace': 1}}])
def test_explicit_inherited_picks_are_authoritative(cp, saved):
    put(cp, POLICY_PREFIX+'sid', saved)
    receipt(cp, 'own', session_id='sid', operation='reasoning')
    receipt(cp, 'branch', session_id='parent', operation='branch', branched_session_id='sid', revision=5)
    receipt(cp, 'parent', session_id='parent', operation='workspace', revision=1)
    compare(cp)


@pytest.mark.parametrize('revision', [None, -1, 0, 4, 5, 6, 4.5, '4', True, {}, []])
def test_legacy_branch_before_bound_preserves_sql_storage_comparison(cp, revision):
    put(cp, POLICY_PREFIX+'sid', {})
    receipt(cp, 'branch', session_id='parent', operation='branch', branched_session_id='sid', revision=5)
    receipt(cp, 'parent', session_id='parent', operation='workspace', revision=revision)
    compare(cp)


def test_legacy_multilevel_inheritance_uses_first_key_order_branch(cp):
    for sid in ('sid', 'parent'):
        put(cp, POLICY_PREFIX+sid, {})
    # Deliberately reverse insertion order. Original key-index walk wins, not a later receipt.
    receipt(cp, 'zbranch', session_id='wrong', operation='branch', branched_session_id='sid', revision=9)
    receipt(cp, 'abranch', session_id='parent', operation='branch', branched_session_id='sid', revision=5)
    receipt(cp, 'grandbranch', session_id='grand', operation='branch', branched_session_id='parent', revision=2)
    receipt(cp, 'grandpick', session_id='grand', operation='model', revision=1)
    receipt(cp, 'parentpick', session_id='parent', operation='reasoning', revision=4)
    receipt(cp, 'too-late', session_id='parent', operation='workspace', revision=5)
    receipt(cp, 'wrongpick', session_id='wrong', operation='workspace', revision=1)
    assert compare(cp) == {'model', 'reasoning'}


@pytest.mark.parametrize('status', [409, 503])
def test_readiness_and_cp_failure_raise_without_empty_or_local_fallback(cp, status):
    cp.read_reply = status, {'detail': {'reason': 'storage_unavailable'}}
    error = None
    try:
        cp.runtime.policy_picks('sid')
    except PersistenceError as exc:
        error = exc
    assert error is not None and cp.reads == 1 and cp.replaces == 0


def test_readonly_and_dead_closed_transport(cp):
    cp.runtime = AuroraRuntime(Context(cp.ctx.transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner))
    assert compare(cp) == set()
    transport = AuroraTransport(base_url='http://127.0.0.1:4')
    try:
        cp.runtime = AuroraRuntime(Context(transport, cp.ctx.scope, True, coordination_owner=cp.ctx.coordination_owner))
        with pytest.raises(PersistenceError):
            cp.runtime.policy_picks('sid')
    finally:
        transport.close()
    with pytest.raises(PersistenceError):
        cp.runtime.policy_picks('sid')


@pytest.mark.parametrize('value', ['{"operation":"model","session_id":"sid"}',
                                  [{'operation': 'model', 'session_id': 'sid'}], 12, None])
def test_result_must_be_object_not_reparsed_string_or_array(cp, value):
    put(cp, 'gateway.mutation.v1.pick', {'result': value})
    assert compare(cp) == set()


@pytest.mark.parametrize('bound', ['5', [], {}, None, 5.5])
def test_branch_bound_type_is_not_coerced_to_integer(cp, bound):
    put(cp, POLICY_PREFIX+'sid', {})
    receipt(cp, 'branch', session_id='parent', operation='branch', branched_session_id='sid', revision=bound)
    receipt(cp, 'pick', session_id='parent', operation='model', revision=9)
    compare(cp)


@pytest.mark.parametrize('status,payload', [(409, {'detail': {'reason': 'owner_mismatch'}}),
                                         (409, {'detail': {'reason': 'revision_conflict'}}),
                                         (200, {}), (200, b'not-json'), (0, b'')])
def test_unknown_or_refused_read_is_not_replayed_or_downgraded(cp, status, payload):
    cp.read_reply = status, payload
    error = None
    try:
        cp.runtime.policy_picks('sid')
    except PersistenceError as exc:
        error = exc
    assert error is not None and cp.reads == 1 and cp.replaces == 0


def test_label_only_explicit_api_contract_remains_separate(cp):
    runtime = AuroraRuntime(Context(cp.ctx.transport, cp.ctx.scope, True))
    assert runtime.policy_picks('sid') == {'decoy'}
    assert cp.reads == 0 and cp.replaces == 0


@pytest.mark.parametrize('revision,bound', [('4', '5'), ('6', '5'), ('4', 5), (4, '5'),
                                         (None, '5'), (4, None), (None, None), ([], {}), ({}, [])])
def test_legacy_revision_storage_classes_match_original(cp, revision, bound):
    put(cp, POLICY_PREFIX+'sid', {})
    receipt(cp, 'branch', session_id='parent', operation='branch', branched_session_id='sid', revision=bound)
    receipt(cp, 'pick', session_id='parent', operation='model', revision=revision)
    compare(cp)


def test_unbounded_receipts_and_no_runtime_epoch_or_session_read(cp, monkeypatch):
    monkeypatch.setattr(AuroraSessions, '_fetch', lambda *a: pytest.fail('No session row read for receipt history'))
    cp.snapshot['authority']['epochs'] = []
    for n in range(600):
        receipt(cp, f'{n:04}', session_id='other', operation='workspace')
    receipt(cp, 'last', session_id='sid', operation='model')
    assert compare(cp) == {'model'}


@pytest.mark.parametrize('raw', ['{"picks": ["model"], "picks": ["reasoning"]}',
                               '{"picks": ["literal\\u0000TEXT", "custom"]}'])
def test_saved_binding_python_json_contract_not_json1(cp, raw):
    put(cp, POLICY_PREFIX+'sid', raw)
    compare(cp)


@pytest.mark.parametrize('raw', ['not JSON', '{}\x00suffix', '{"picks":null}'])
def test_malformed_saved_binding_raises_original_error_without_fallback(cp, raw):
    put(cp, POLICY_PREFIX+'sid', raw)
    holder = state.Oracle(cp.snapshot)
    try:
        try:
            original.policy_picks(holder, 'sid')
        except (TypeError, ValueError) as exc:
            error_type = type(exc)
        else:
            pytest.fail('Fixture must exercise original malformed binding')
    finally:
        holder.conn.close()
    with pytest.raises(error_type):
        cp.runtime.policy_picks('sid')
    assert cp.replaces == 0 and cp.reads == 1
